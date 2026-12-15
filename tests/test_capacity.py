"""SQLite page pressure is independent of the compressed snapshot budget."""
import random
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from watcher import history
from watcher.history import History
from watcher.recovery import storage_full
from watcher.scanning import Snapshot

NOW = 1_798_000_000


class CapacityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for setting, size in (("DATABASE_LIMIT", 256 * 1024), ("SNAPSHOT_BUDGET", 192 * 1024)):
            limit = patch.object(history, setting, size)
            limit.start()
            self.addCleanup(limit.stop)
        self.db = self.store(4096)
        self.random = random.Random(33103)

    def store(self, page_size):
        folder = self.base / str(page_size)
        history.prepare(folder)
        with closing(sqlite3.connect(folder / "history.sqlite3")) as db, db:
            db.execute(f"PRAGMA page_size={page_size}")
            db.execute(f"PRAGMA application_id={history.APP_ID}")
        return History(folder, existing=True)

    def measurement(self, at, size=31):
        return Snapshot("/safe", "disk", at-1, at, 5792057,
                        folders={".": [1048576, 1048576, 1]},
                        recent=[(self.random.randbytes(size * 1024).hex(), 0)])

    def fill(self, store, remaining=0):
        """Hold pages not available to the pruning policy, as a large index would."""
        with store.connection() as db:
            page = db.execute("PRAGMA page_size").fetchone()[0]
            maximum = db.execute("PRAGMA max_page_count").fetchone()[0]
            db.execute("CREATE TABLE padding(value BLOB)")
            available = store._available_pages(db, maximum)
            db.execute("INSERT INTO padding VALUES(zeroblob(?))",
                       ((available - remaining) * (page - 4),))
            self.assertEqual(store._available_pages(db, maximum), remaining)

    def test_quota_retry_commits_one_sample_and_protects_two_newest(self):
        # The path in a sample is also present in its scope index.
        for i in range(18):
            self.db.sample("/watched/long-source-" + str(i) + "x"*1400,
                           "other-disk", NOW-2000+i*60, 10)
        self.db.save(self.measurement(NOW-1600))
        self.db.save(self.measurement(NOW-900))
        with self.assertLogs("wastewatcher", "WARNING"):
            self.db.save(self.measurement(NOW-200))
        self.assertEqual(self.db.index("/safe", "disk"), [(2, NOW-900), (3, NOW-200)])
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone(), (21,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertEqual(self.db.load(3).finished, NOW-200)

        # A larger body fits the compressed-byte budget, but not the DB.
        # Neither the matching sample nor any candidate evictions can survive.
        with self.assertLogs("wastewatcher", "WARNING") as logs, \
                self.assertRaises(sqlite3.OperationalError) as failed:
            self.db.save(self.measurement(NOW, 140))
        self.assertTrue(storage_full(failed.exception))
        self.assertLessEqual(len(logs.output), 2)
        self.assertEqual(self.db.index("/safe", "disk"), [(2, NOW-900), (3, NOW-200)])
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone(), (21,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_full_minute_sample_uses_only_spare_snapshot_pages(self):
        # Incoming long path forces overflow; cheap detail frees enough space.
        for store in (self.db, self.store(1024), self.store(8192)):
            with self.subTest(page_size=store.directory.name):
                for i in range(3):
                    store.save(self.measurement(NOW-30+i*10))
                self.fill(store)
                root = "/long/" + "x" * 9300
                with self.assertLogs("wastewatcher", "WARNING"):
                    store.sample(root, "other", NOW, 2)
                self.assertEqual(store.index("/safe", "disk"), [(2, NOW-20), (3, NOW-10)])
                self.assertEqual(store.timeline(root, "other", 0, NOW), [(NOW, 2)])
                with store.connection() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone(), (4,))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_full_minute_sample_cannot_evict_last_comparison_pair(self):
        for i in range(2):
            self.db.save(self.measurement(NOW-20+i*10))
        self.fill(self.db)
        with self.assertLogs("wastewatcher", "WARNING"), self.assertRaises(sqlite3.OperationalError) as failed:
            self.db.sample("/long/" + "x"*9300, "other", NOW, 0)
        self.assertTrue(storage_full(failed.exception))
        self.assertEqual(self.db.index("/safe", "disk"), [(1, NOW-20), (2, NOW-10)])
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone(), (2,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_optional_headroom_protects_daily_anchors_and_pairs(self):
        for i in range(3):
            self.db.save(self.measurement(NOW-3*86400+i*86400, size=3))
        self.fill(self.db)
        with self.db.connection() as db:
            self.db._reserve(db, NOW, 64, 4096, 4, elective=True)
        self.assertEqual(self.db.usage("/safe", "disk").area_count, 3)
