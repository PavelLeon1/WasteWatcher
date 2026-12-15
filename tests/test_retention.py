"""Balanced profile boundaries, shared budgets and transactional migration."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from watcher import history
from watcher.history import History, HistoryUsage, PROJECT
from watcher.retention import HOUR, LIFETIME, Record, prune_ids
from watcher.scanning import MIB, Snapshot

DAY = 24 * HOUR
NOW = datetime(2026, 1, 31, 12, 17, tzinfo=timezone.utc).timestamp()


def utc(at):
    return datetime.fromtimestamp(at, timezone.utc)


class RetentionPolicyTests(unittest.TestCase):
    @patch("watcher.retention._local_time", utc)
    def test_exact_tier_edges_late_inserts_and_tied_times(self):
        # The 6 h and 48 h boundaries cut through a clock hour and day.
        ages = [0, 60, 6*HOUR-1, 6*HOUR-2, 6*HOUR, 6*HOUR+1, 6*HOUR,
                48*HOUR-1, 48*HOUR, 48*HOUR+1, 49*HOUR, 30*DAY]
        rows = [Record(i, "C", "v", NOW-age, 1) for i, age in enumerate(ages)]
        # ID 6 wins the tied times, but a larger ID never beats a later time.
        self.assertEqual(set(prune_ids(rows, NOW, 100)), {4, 5, 9, 10})

    def test_local_midnight_and_repeated_hour(self):
        # Simulate the UTC+02 -> +01 fallback without requiring a tzdata
        # installation or changing the machine's time zone.
        def epoch(day, hr, minute):
            return datetime(2026, 10, day, hr, minute, tzinfo=timezone.utc).timestamp()

        def local(at):
            offset = 2 if at < epoch(25, 1, 0) else 1
            return datetime.fromtimestamp(at, timezone(timedelta(hours=offset)))

        times = [(19, 21, 55), (19, 22, 5), (19, 22, 25), (25, 0, 20), (25, 0, 40),
                 (25, 1, 20), (25, 1, 40), (25, 8, 4), (25, 8, 5)]
        rows = [Record(i, "C", "v", epoch(*t), 1) for i, t in enumerate(times)]
        with patch("watcher.retention._local_time", local):
            self.assertEqual(set(prune_ids(rows, rows[-1].at, 100)), {1, 3, 5})

    @patch("watcher.retention._local_time", utc)
    def test_budget_thins_intermediate_then_hourly_before_daily(self):
        ages = [0, 60, 120, HOUR, 7*HOUR, 8*HOUR, 4*DAY, 5*DAY]
        rows = [Record(i, "C", "v", NOW-age, 1) for i, age in enumerate(ages)]
        self.assertEqual(prune_ids(rows, NOW, 7), [2])
        self.assertEqual(prune_ids(rows, NOW, 5), [2, 5, 4])
        self.assertEqual(set(prune_ids(rows, NOW, 4)), {2, 3, 4, 5})

    @patch("watcher.retention._local_time", utc)
    def test_busy_scope_cannot_evict_other_scopes_comparison_pairs(self):
        rows = [Record(i, "A", "v1", NOW-i*60, 2) for i in range(7)]
        # Separate volume at the same path and separate folder on same volume.
        for key, target, volume in [(7, "A", "v2"), (9, "B", "v1")]:
            rows.extend([Record(key, target, volume, NOW-5*DAY, 1),
                         Record(key+1, target, volume, NOW-5*DAY-60, 1)])
        self.assertEqual(set(prune_ids(rows, NOW, 8, incoming=0)), {2, 3, 4, 5, 6})
        # Space for one per area but not two. A new measurement cannot go missing.
        self.assertEqual(set(prune_ids(rows, NOW, 4, incoming=0)), {1, 2, 3, 4, 5, 6, 8, 10})
        self.assertEqual(set(prune_ids(rows, NOW, 2, incoming=0)), set(range(1, 11)))

    @patch("watcher.retention._local_time", utc)
    def test_evict_from_largest_contributor_before_older_light_scope(self):
        rows = [Record(i, "A", "v1", NOW-i*DAY, 2) for i in range(4)]
        rows += [Record(i, "B", "v2", NOW-i*DAY, 1) for i in range(4, 7)]
        self.assertEqual(prune_ids(rows, NOW, 10), [3])

    @patch("watcher.retention._local_time", utc)
    def test_month_at_modelled_snapshot_size(self):
        # The approved synthetic profile, not real filesystem measurements.
        for minutes, expected in ((67, 72), (12, 102)):
            with self.subTest(minutes=minutes):
                times = range(int(NOW), int(NOW)-LIFETIME-1, -minutes*60)
                rows = [Record(i, "C", "v", at, 3_155_640) for i, at in enumerate(times)]
                deleted = set(prune_ids(rows, NOW, history.SNAPSHOT_BUDGET))
                kept = [row for row in rows if row.key not in deleted]
                self.assertEqual(len(kept), expected)
                self.assertGreater(NOW - kept[-1].at, 29*DAY)
                self.assertLessEqual(sum(row.size for row in kept), 384*MIB)


class RetentionStorageTests(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.db = History(self.base / "state")
        self.root = str(self.base / "drive")

    def save(self, at, volume="v"):
        self.db.save(Snapshot(self.root, volume, at-1, at, 100))

    def test_usage_tracks_all_bytes_and_scoped_depth_without_loading(self):
        empty = HistoryUsage(0, 384*MIB, 0, 0, None, None)
        self.assertEqual(self.db.usage(self.root, "v"), empty)
        self.save(NOW-120)
        self.save(NOW-70, "other")
        self.save(NOW)
        with self.db.connection() as db:
            total = sum(len(row[0]) for row in db.execute("SELECT body FROM snaps"))
        with patch("watcher.history.zlib.decompress", side_effect=AssertionError):
            self.assertEqual(self.db.usage(self.root, "v"), HistoryUsage(total, 384*MIB, 3, 2, NOW-120, NOW))
            self.assertEqual(self.db.usage(self.root, "absent"), HistoryUsage(total, 384*MIB, 3, 0, None, None))

    def test_expiry_runs_on_polls_without_snapshots_and_preserves_every_sample(self):
        self.save(NOW-LIFETIME-1)
        self.save(NOW-LIFETIME)
        for offset in (120, 60, 15, 0):
            self.db.sample(self.root, "v", NOW-offset, offset)
        self.assertEqual([at for _, at in self.db.index(self.root, "v")], [NOW-LIFETIME])
        self.assertEqual(self.db.timeline(self.root, "v", 0, NOW),
                         [(NOW-LIFETIME, 100), (NOW-120, 120), (NOW-60, 60), (NOW-15, 15), (NOW, 0)])
        self.db.sample(self.root, "other", NOW+1, 0)
        self.assertEqual(self.db.index(self.root, "v"), [])
        self.assertEqual(len(self.db.timeline(self.root, "v", 0, NOW)), 4)

    @patch("watcher.retention._local_time", utc)
    def test_polls_thin_hourly_without_scans(self):
        for offset in (121, 120, 60, 0):
            self.save(NOW-offset)
        with patch.object(self.db, "_thin", wraps=self.db._thin) as thin:
            for offset in (0, 60, 120, 6*HOUR):
                self.db.sample(self.root, "v", NOW+offset, 0)
            self.assertEqual(thin.call_count, 1)
        self.assertEqual([at for _, at in self.db.index(self.root, "v")], [NOW-60, NOW])
        self.assertEqual(len(self.db.timeline(self.root, "v", 0, NOW+6*HOUR)), 8)

    def test_desktop_maintenance_with_idle_observer_skips_busy_writer(self):
        self.save(NOW-LIFETIME-1)
        self.save(NOW-LIFETIME)
        idle = History(self.db.directory, existing=True)
        with patch("watcher.history.time.time", return_value=NOW), \
                patch("watcher.history.time.monotonic", return_value=20) as clock:
            with closing(sqlite3.connect(self.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                idle.maintain()
                self.assertEqual(len(idle.index(self.root, "v")), 2)
            idle.maintain()  # Throttled until next minute.
            self.assertEqual(len(idle.index(self.root, "v")), 2)
            clock.return_value += 60
            idle.maintain()
            self.assertEqual([at for _, at in idle.index(self.root, "v")], [NOW-LIFETIME])
            self.assertEqual(idle.timeline(self.root, "v", 0, NOW), [(NOW-LIFETIME, 100)])

    def test_actual_size_is_enforced_and_failure_rolls_back_evictions(self):
        self.save(NOW-30)
        self.save(NOW-10)
        before = self.db.index(self.root, "v")
        with self.db.connection() as db:
            db.execute("""CREATE TRIGGER reject_sample BEFORE INSERT ON samples
                          BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        with patch.object(history, "SNAPSHOT_BUDGET", 8):
            with self.assertRaises(ValueError):
                self.db._store(Snapshot(self.root, "v", NOW, NOW), self.root, b"oversized")
            with self.assertRaises(sqlite3.IntegrityError):
                self.db._store(Snapshot(self.root, "v", NOW, NOW), self.root, b"12345678")
            self.assertEqual(self.db.index(self.root, "v"), before)
            with self.db.connection() as db:
                db.execute("DROP TRIGGER reject_sample")
            self.db._store(Snapshot(self.root, "v", NOW, NOW), os.path.normcase(self.root), b"12345678")
            self.assertEqual(self.db.usage(self.root, "v"), HistoryUsage(8, 8, 1, 1, NOW, NOW))
        self.assertEqual(len(self.db.timeline(self.root, "v", 0, NOW)), 3)

    def test_page_limit_on_existing_database_and_non_default_page_size(self):
        for page_size in (4096, 8192):
            with self.subTest(page_size=page_size):
                folder = self.base / str(page_size)
                history.prepare(folder)
                with closing(sqlite3.connect(folder / "history.sqlite3")) as db, db:
                    db.execute(f"PRAGMA page_size={page_size}")
                    db.execute(f"PRAGMA application_id={history.APP_ID}")
                    db.execute("CREATE TABLE snaps(id INTEGER PRIMARY KEY, target TEXT, volume TEXT, at REAL, body BLOB)")
                    db.execute("INSERT INTO snaps VALUES(1, 'old', 'v', ?, X'0102')", (NOW,))
                opened = History(folder, existing=True)
                with opened.connection() as db:
                    self.assertEqual(db.execute("PRAGMA page_size").fetchone()[0], page_size)
                    pages = db.execute("PRAGMA max_page_count").fetchone()[0]
                    self.assertEqual(pages * page_size, 512*MIB)
                    self.assertEqual(db.execute("SELECT body FROM snaps").fetchone()[0], b"\x01\x02")
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
