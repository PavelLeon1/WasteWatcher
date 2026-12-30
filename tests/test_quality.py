import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from watcher import accounting, scanning, views
from watcher.history import History, PROJECT
from watcher.scanning import MIB, Snapshot
from watcher.views import snapshot_notice, volume_breakdown


class CoverageTest(unittest.TestCase):
    def setUp(self):
        (PROJECT / "tmp").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "area"
        self.root.mkdir()
        self.history = History(self.root.parent / "state")

    def test_capacity_is_historical_and_never_charged_to_a_folder(self):
        snap = Snapshot(self.root.anchor, "disk", 1, free=200, capacity=1000)
        remainder, note = volume_breakdown(snap, 600, current_capacity=5000)
        self.assertEqual(remainder, 200)
        self.assertIn("75.0 %", note)
        self.assertNotIn("Оценка", note)
        self.assertEqual(volume_breakdown(snap, 800)[0], 0)
        remainder, note = volume_breakdown(snap, 810)
        self.assertEqual(remainder, 0)
        self.assertIn("превышает", note)
        snap.capacity = None
        self.assertEqual(volume_breakdown(snap, 600)[0], 0)
        self.assertIn("Оценка", volume_breakdown(snap, 600, 1000)[1])
        snap.root = str(self.root)
        self.assertEqual(volume_breakdown(snap, 600, 1000), (0, ""))

    def test_snapshot_records_extrema_even_without_background_observer(self):
        (self.root / "file").touch()
        clock = SimpleNamespace(time=time.time, perf_counter=time.perf_counter,
                                monotonic=iter([0, 0, 61]).__next__)
        with (patch.object(scanning, "time", clock),
              patch.object(scanning, "space", side_effect=[900*MIB, 100*MIB]),
              patch.object(scanning, "volume_space", return_value=(2000*MIB, 910*MIB))):
            snap = self.history.capture(self.root)
        stored = self.history.load(1)
        self.assertEqual(stored.capacity, 2000*MIB)
        self.assertEqual((stored.free_min, stored.free_max), (100*MIB, 910*MIB))
        self.assertIn("810.0 МиБ", snapshot_notice(None, stored))
        self.assertEqual(stored.free, snap.free)

    def test_unstable_balance_does_not_claim_precise_share(self):
        snap = Snapshot(self.root.anchor, "disk", 1, capacity=9000*MIB, free=4000*MIB,
                        free_min=4000*MIB - 512*MIB, free_max=4000*MIB)
        self.assertNotIn("%", volume_breakdown(snap, MIB)[1])
        self.assertIn("512.0 МиБ", views.balance_warning(snap))
        snap.free_min += 1
        self.assertIn("%", volume_breakdown(snap, MIB)[1])
        snap.holes["."] = {"files:" + accounting.UNVERIFIED: 1}
        self.assertNotIn("%", volume_breakdown(snap, MIB)[1])
        self.assertIn(accounting.UNVERIFIED, snapshot_notice(snap, None))

    def test_root_replaced_on_same_device_aborts_without_publication(self):
        original = self.root.lstat()
        replacement = SimpleNamespace(st_dev=original.st_dev, st_ino=original.st_ino + 1)
        with (patch.object(scanning, "checked_directory",
                           side_effect=[(self.root, original), (self.root, replacement)]),
              self.assertLogs("wastewatcher", "WARNING") as logs,
              self.assertRaises(OSError)):
            self.history.capture(self.root)
        self.assertIn("root_identity_changed", str(logs.output))
        self.assertNotIn(str(self.root), str(logs.output))
        self.assertFalse(self.history.index(self.root, str(original.st_dev)))
        self.assertFalse(self.history.timeline(self.root, str(original.st_dev), 0, time.time()))

    def test_unknown_data_is_not_presented_as_stable(self):
        before = Snapshot(str(self.root), "disk", 1)
        after = Snapshot(str(self.root), "disk", 2, free_min=42, free_max=43)
        self.assertIn("мало замеров", snapshot_notice(before, after))
        self.assertNotIn("ограничена", snapshot_notice(None, after))
        after.holes["missing"] = {"tree:нет доступа": 1}
        self.assertIn("путей с пропусками — 1", snapshot_notice(None, after))
