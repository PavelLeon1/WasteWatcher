from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from watcher import history, observer_controls, resources, scanning, usn
from watcher.scanning import MIB, Snapshot


class PackedRowsTests(unittest.TestCase):
    def test_roundtrip_boundaries_collisions_and_empty_directories(self):
        rows = usn.PackedRows(usn.CACHE_LIMIT)
        values = [b"", b"x" * usn.BLOCK_SIZE, b"a", b"b" * (2 * usn.BLOCK_SIZE), b"", b"c" * 250]
        for i, data in enumerate(values):
            rows.add(i * 65536 + 1, -i, data)
        rows.seal()
        for i in [3, 0, 5, 1, 4, 2, 1]:
            self.assertEqual(rows.get(i * 65536 + 1), (-i, values[i]))
        self.assertIsNone(rows.get(7 * 65536 + 1))
        self.assertEqual(len(rows), len(values))

    def test_truncated_block_discarded(self):
        rows = usn.PackedRows(MIB)
        rows.add(1, 123, b"hello")
        rows.seal()
        length, block = rows.blocks[0]
        rows.blocks[0] = (length, block[:-1])
        with self.assertRaises(usn.InvalidJournal):
            rows.get(1)

    def test_out_of_range_file_time_forces_new_measurement(self):
        from types import SimpleNamespace
        run = usn.Pass((1, 1), usn.Cursor(1, 0, 100), None, 0, MIB)
        run.store(SimpleNamespace(st_ino=5, st_mtime_ns=2**63), b"")
        self.assertFalse(run.rows)

    def test_index_cost_and_bounded_collision_chain(self):
        rows = usn.PackedRows(usn.CACHE_LIMIT)
        for i in range(10000):
            rows.add(i, i, b"x" * 80)
        rows.seal()
        self.assertLess(rows.storage_bytes(), MIB)
        small = usn.PackedRows(1024)
        for i in range(70):
            small.add(i, 0, b"x")
        self.assertIsNone(small.get(0))
        self.assertEqual(small.get(69), (0, b"x"))


class ScanStatsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=history.PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "scope"
        self.root.mkdir()
        self.store = history.History(Path(tmp.name) / "history")
        self.volume = str(self.root.stat().st_dev)
        observer_controls.configure(self.store.directory, "area", str(self.root))
        self.now = 1800000000

    def add(self, incremental=False, *, root=None, volume=None, **options):
        self.now += 60
        stats = dict(elapsed_ms=2000, cpu_ms=1200, measured=40, reused=60 if incremental else 0,
                     reused_dirs=5 if incremental else 0, cache_bytes=12345,
                     speed="auto", background=1, power="mains")
        stats.update(options)
        self.store.save(Snapshot(str(root or self.root), volume or self.volume, self.now-2, self.now),
                        stats=stats)

    def latest(self):
        return observer_controls.overview(self.store.directory, True)["recent"][0]["stats"]

    def test_resources_are_optional_validated_and_pruned_with_snapshot(self):
        readings = dict(availableMiB=377, memoryLimited=4, minFrequency=8,
                        maxFrequency=100, busyFrequency=17, lowBusyStreak=3)
        self.add(resources=readings)
        self.assertEqual(self.latest()["resources"], readings)
        with self.store.connection() as db:
            db.execute("UPDATE scan_resources SET busy_frequency=101")
        self.assertIsNone(self.latest()["resources"])
        self.add()
        self.assertIsNone(self.latest()["resources"])
        with self.store.connection() as db:
            db.execute("DELETE FROM snaps WHERE id=1")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM scan_resources").fetchone()[0], 0)
            db.execute("DROP TABLE scan_resources")
        self.assertIsNone(self.latest()["resources"])
        self.assertEqual(self.latest()["measured"], 40)

    def test_capture_low_memory_preserves_snapshot_and_reports_missing_frequency(self):
        (self.root / "sample").write_bytes(b"test")
        pace = scanning.BackgroundPace(threading.Event(), "auto")
        with (patch.object(resources, "memory_sample", return_value=(377*MIB, 8000*MIB)),
              patch.object(resources.Frequency, "open")):
            snap = self.store.capture(self.root, pace=pace)
        result = self.latest()
        self.assertEqual(result["measured"], 1)
        self.assertEqual(result["resources"]["availableMiB"], 377)
        self.assertGreater(result["resources"]["memoryLimited"], 0)
        self.assertIsNone(result["resources"]["minFrequency"])
        self.assertEqual(self.store.load(1).folders, snap.folders)

    def test_interrupt_before_packing_preserves_previous_history(self):
        self.store.capture(self.root)
        before = self.store.load(1)
        with (patch.object(resources, "memory_sample", return_value=(1500*MIB, 8000*MIB)) as read,
              self.assertRaises(scanning.MemoryPressure)):
            def critical(snap, cancelled):
                read.return_value = (12*MIB, 8000*MIB)
            self.store.capture(self.root, diagnostic=critical)
        self.assertEqual(self.store.load(1), before)
        with self.store.connection() as db:
            for table in ("snaps", "scan_stats", "samples"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone(), (1,))

    def test_only_same_volume_scope_power_speed_and_worker(self):
        self.add()
        self.add(root=self.root / "other")
        self.add(volume="other")
        self.add(power="battery")
        self.add(speed="quiet")
        self.add(background=0)
        self.add(cache_bytes=0)
        self.add(True, elapsed_ms=3000)
        stats = self.latest()
        self.assertEqual(stats["baseline"], dict(number=1, elapsedMs=2000, cpuMs=1200))
        self.assertEqual(stats["elapsedMs"], 3000)
        self.assertEqual(stats["reused"], 60)
        self.add(True, power="mixed")
        self.assertIsNone(self.latest()["baseline"])

    def test_cleanup_and_legacy_reader(self):
        self.add()
        self.add(True)
        with self.store.connection() as db:
            db.execute("DELETE FROM snaps WHERE id=1")
            self.assertEqual(db.execute("SELECT id FROM scan_stats").fetchall(), [(2,)])
        self.assertIsNone(self.latest()["baseline"])
        with self.store.connection() as db:
            db.execute("DROP TABLE scan_stats")
        self.assertIsNone(self.latest())

    def test_empty_manual_and_corrupt_counts(self):
        self.store.capture(self.root)
        stats = self.latest()
        self.assertEqual(stats["measured"], 0)
        self.assertEqual(stats["cacheBytes"], 0)
        with self.store.connection() as db:
            db.execute("UPDATE scan_stats SET cpu_ms=-1")
        self.assertIsNone(self.latest())

    def test_corruption_retries_full_without_false_savings(self):
        folder = self.root / "test"
        folder.mkdir()
        (folder / "test.bin").write_bytes(b"abc")
        info = self.root.stat()
        cache = usn.Cache()
        def state():
            return usn.Pass((info.st_dev, info.st_ino), usn.Cursor(1, 0, 50), cache.last, 0, MIB)

        with (patch.object(cache, "begin", side_effect=lambda *args: state()),
              patch.object(usn.Pass, "finish", return_value=True)):
            first = self.store.capture(self.root, cache=cache)
            cache.last.rows.seal()
            cache.last.rows.blocks[0] = (12, b"invalid")
            second = self.store.capture(self.root, cache=cache)
        self.assertEqual(first.folders, second.folders)
        self.assertIsNone(cache.last)
        self.assertEqual(self.latest()["reusedDirs"], 0)
        self.assertEqual(self.latest()["measured"], 1)
