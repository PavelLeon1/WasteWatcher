import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from watcher import history, winui_bridge as bridge
from watcher.retention import HOUR, LIFETIME
from watcher.scanning import Snapshot


class PinTests(unittest.TestCase):
    def setUp(self):
        scratch = history.PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "history"
        self.store = history.History(self.directory)
        self.root = history.PROJECT.anchor
        self.at = 1800000000
        self.save(self.at)
        self.key = bridge.dashboard(self.directory)["choices"][0]["key"]

    def save(self, at, volume="1234"):
        self.store.save(Snapshot(self.root, volume, at - 5, at, free=500, capacity=900))

    def test_only_explicit_write_upgrades_old_history_and_preserves_body(self):
        with self.store.connection() as db:
            db.execute("DROP TRIGGER preserve_pinned_snapshot")
            db.execute("DROP TABLE snapshot_pins")
            body = db.execute("SELECT body FROM snaps").fetchone()
        initial = self.store.path.read_bytes()
        self.assertFalse(bridge.dashboard(self.directory)["choices"][0]["pinned"])
        self.assertEqual(self.store.path.read_bytes(), initial)
        with patch("watcher.history.zlib.decompress", side_effect=AssertionError):
            for _ in range(2):
                self.assertEqual(bridge.set_pin(self.directory, self.key, "1234", True), "pinned")
        with history.History(self.directory, existing=True).connection() as db:
            self.assertEqual(db.execute("SELECT body FROM snaps").fetchone(), body)
            self.assertEqual(history.pinned_sizes(db), {1: len(body[0])})
        self.assertTrue(bridge.dashboard(self.directory)["choices"][0]["pinned"])

    def test_expiry_and_legacy_delete_leave_anchor_but_not_its_samples(self):
        bridge.set_pin(self.directory, self.key, "1234", True)
        self.save(self.at + 60)
        with self.store.connection() as db:
            db.execute("DELETE FROM snaps WHERE at < ?", (self.at + 120,))
            self.assertEqual(db.execute("SELECT id FROM snaps").fetchall(), [(1,)])
        later = self.at + LIFETIME + 100
        self.save(later)
        data = bridge.dashboard(self.directory)
        self.assertEqual([x["pinned"] for x in data["choices"]], [False, True])
        self.assertEqual(len(self.store.timeline(self.root, "1234", 0, later)), 1)
        self.assertEqual(bridge.set_pin(self.directory, self.key, "1234", False), "unpinned")
        self.assertEqual(len(self.store.index(self.root, "1234")), 2)
        self.store.sample(self.root, "1234", later + 1, 200)
        self.assertEqual(len(self.store.index(self.root, "1234")), 1)

    def test_pin_survives_thinning_and_full_page_pressure_and_counts_in_budget(self):
        bridge.set_pin(self.directory, self.key, "1234", True)
        for offset in range(1, 5):
            self.save(self.at + offset)
        with self.store.connection() as db:
            total = db.execute("SELECT SUM(length(body)) FROM snaps WHERE id IN (1,5)").fetchone()[0]
            self.store._thin(db, self.at + 8 * HOUR, None, total)
            self.assertEqual(db.execute("SELECT id FROM snaps ORDER BY id").fetchall(), [(1,), (5,)])
            self.store._reserve(db, self.at, 1, 4096, 1000000, keep_pairs=False)
            self.assertEqual(db.execute("SELECT id FROM snaps").fetchall(), [(1,)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_pin_quota_is_global_and_never_evicts_existing_snapshots(self):
        bridge.set_pin(self.directory, self.key, "1234", True)
        self.save(self.at + 60, "other")
        other = bridge.dashboard(self.directory)["choices"][0]
        with self.store.connection() as db:
            size = sum(history.pinned_sizes(db).values())
        with patch.object(history, "PIN_BUDGET", size):
            self.assertEqual(bridge.set_pin(self.directory, other["key"], "other", True), "limit")
        with self.store.connection() as db:
            self.assertEqual(history.pinned_sizes(db), {1: size})
            self.assertEqual(db.execute("SELECT count(*) FROM snaps").fetchone()[0], 2)

    def test_reject_stale_key_wrong_volume_and_drive(self):
        for key, volume, drive in [(self.key, "old", None), ("1@0.0", "1234", None),
                                   (self.key, "1234", "missing")]:
            with self.assertRaises(bridge.ExpiredSelection):
                bridge.set_pin(self.directory, key, volume, True, drive)
        self.save(self.at + 1, "new")
        with self.assertRaises(bridge.ExpiredSelection):
            bridge.set_pin(self.directory, self.key, "1234", True)
        with self.store.connection() as db:
            self.assertFalse(history.pinned_sizes(db))
