import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from watcher import history, scanning, usn, usn_store as disk


def running():
    return False


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.cursor = usn.Cursor(41, 101, 200)
        self.identity = (21, 22)
        self.run = usn.Pass(self.identity, self.cursor, None, time.monotonic(), usn.CACHE_LIMIT)
        self.run.opened = {45, 114, 198}
        self.run.full_wall -= 30
        self.at = time.time()

    def add(self, key, name):
        data = bytearray()
        if name is not None:
            usn.append_entry(data, name)
            usn.append_entry(data, "example", 202, 105, 4096, 2, 1000)
        self.run.store(SimpleNamespace(st_ino=key, st_mtime_ns=1000), data)

    def encode(self):
        self.run.rows.seal()
        return disk._encode(self.run, self.at, running)

    def decode(self, raw):
        return disk._decode(raw, self.identity, self.at, self.run.limit, running)

    def test_roundtrip_multiblock_open_ids_and_original_full_age(self):
        for i in range(1, 2001):
            self.add(i, "каталог" if i % 4 else None)
        self.assertGreater(len(self.run.rows.blocks), 0)
        raw = self.encode()
        state = self.decode(raw)
        self.assertEqual(state.rows.heads, self.run.rows.heads)
        self.assertEqual(state.rows.index, self.run.rows.index)
        self.assertEqual(state.rows.blocks, self.run.rows.blocks)
        self.assertEqual(state.used, self.run.used)
        self.assertEqual(state.cursor, self.cursor)
        self.assertEqual(state.full_wall, self.run.full_wall)
        self.assertGreaterEqual(time.monotonic() - state.full_at, 30)
        next_run = usn.Pass(self.identity, self.cursor, state, time.monotonic(), self.run.limit)
        self.assertEqual(next_run.dirty, self.run.opened)
        self.assertIsNone(next_run.lookup(SimpleNamespace(st_ino=45, st_mtime_ns=1000)))
        self.assertEqual(next_run.full_wall, state.full_wall)
        with self.assertRaises(scanning.Cancelled):
            disk._decode(raw, self.identity, self.at, self.run.limit, lambda: True)

    def test_reject_stale_future_wrong_snapshot_and_changed_budget(self):
        self.add(1, None)
        data = self.encode()
        for when in (self.at - 1, self.at + usn.MAX_AGE):
            with patch.object(disk.time, "time", return_value=when), self.assertRaises(usn.InvalidJournal):
                self.decode(data)
        with self.assertRaises(usn.InvalidJournal):
            disk._decode(data, self.identity, self.at + 1, self.run.limit, running)
        with self.assertRaises(usn.InvalidJournal):
            disk._decode(data, self.identity, self.at, 128, running)

    def test_old_checkpoint_survives_six_hours_without_extending_expiry(self):
        self.add(1, "folder")
        self.run.full_wall -= 12 * 3600
        data = self.encode()
        restored = self.decode(data)
        self.assertAlmostEqual(restored.full_wall, self.run.full_wall)
        self.assertEqual(restored.verified_age, 0)
        self.assertGreaterEqual(time.monotonic() - restored.full_at, usn.VERIFY_AFTER)
        with patch.object(disk.time, "time", return_value=self.run.full_wall + usn.MAX_AGE):
            with self.assertRaises(usn.InvalidJournal):
                self.decode(data)
            with self.assertRaises(usn.InvalidJournal):
                self.encode()

    def test_damaged_and_inconsistent_index_never_used(self):
        self.add(1, "test")
        data = self.encode()
        for raw in (data[:-1], data + b"x", bytearray(), data[:40]):
            with self.assertRaises(usn.InvalidJournal):
                self.decode(raw)
        offset = disk.HEADER.size + len(self.run.opened) * disk.ID.size
        for position in (0, offset + 16, offset + 20, offset + 28, len(data) - disk.DIGEST - 1):
            raw = data.copy()
            raw[position] ^= 0x7f
            raw[-disk.DIGEST:] = disk.sha256(raw[:-disk.DIGEST]).digest()
            with self.assertRaises(usn.InvalidJournal):
                self.decode(raw)

    def test_directory_entry_cannot_redirect_scan(self):
        for name in ("", ".", "..", ".. ", "x/y", "x\\y", "x:y", "abc\0def"):
            with self.subTest(name=name):
                row = bytearray()
                usn.append_entry(row, name)
                with self.assertRaises(usn.InvalidJournal):
                    disk._validate_entries(row)


@unittest.skipUnless(os.name == "nt", "Windows DPAPI")
class WindowsCheckpointTests(unittest.TestCase):
    def setUp(self):
        scratch = history.PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.store = history.History(Path(tmp.name) / "data")
        self.root = Path(Path(tmp.name).anchor)
        self.info = self.root.stat()
        self.identity = self.info.st_dev, self.info.st_ino
        self.run = usn.Pass(self.identity, usn.Cursor(41, 101, 200), None, time.monotonic(), usn.CACHE_LIMIT)
        self.run.opened = {98}
        data = bytearray()
        usn.append_entry(data, "private-filename", 98, 112, 4096, 1, 1000)
        self.run.store(SimpleNamespace(st_ino=88, st_mtime_ns=1000), data)
        self.run.rows.seal()
        self.at = time.time()
        self.snap = scanning.Snapshot(str(self.root), str(self.info.st_dev), self.at - 1, self.at, free=500)
        self.store.save(self.snap)
        self.path = disk._path(self.store, self.root)

    def save(self):
        disk.save(self.store, self.root, self.run, self.at, running)

    def restore(self):
        return disk.restore(self.store, self.root, self.info, self.run.limit, running)

    def test_encrypted_restore_matches_and_rejects_another_database(self):
        self.save()
        self.assertNotIn(b"private-filename", self.path.read_bytes())
        self.assertEqual(self.restore().rows.get(88), self.run.rows.get(88))
        other = history.History(self.store.directory.parent / "other")
        other.save(self.snap)
        disk._path(other, self.root).write_bytes(self.path.read_bytes())
        self.assertIsNone(disk.restore(other, self.root, self.info, self.run.limit, running))
        self.snap.finished += 1
        self.store.save(self.snap)
        self.assertIsNone(self.restore())

    def test_atomic_save_limits_and_invalid_data(self):
        self.save()
        previous = self.path.read_bytes()
        for mock in (patch.object(disk.os, "replace", side_effect=PermissionError),
                     patch.object(disk, "TOTAL_LIMIT", 0), patch.object(disk, "_dpapi", side_effect=OSError),
                     patch.object(disk.shutil, "disk_usage", return_value=SimpleNamespace(free=0))):
            with mock:
                self.save()
            self.assertEqual(self.path.read_bytes(), previous)
            self.assertFalse(list(self.store.directory.glob("usn-*.tmp")))
        self.path.write_bytes(previous[:16])
        self.assertIsNone(self.restore())
        with patch.object(disk, "FILE_LIMIT", 5):
            self.assertIsNone(self.restore())

    def test_history_commit_failure_does_not_publish_cache(self):
        cache = usn.Cache()
        with (patch.object(history, "scan", return_value=self.snap),
              patch.object(cache, "begin", return_value=self.run),
              patch.object(self.run, "finish", return_value=True),
              patch.object(self.store, "save", side_effect=OSError),
              patch.object(disk, "save") as publish, self.assertRaises(OSError)):
            self.store.capture(self.root, stop=threading.Event(), cache=cache)
        publish.assert_not_called()

    def test_manual_scan_does_not_use_or_update_disk_cache(self):
        with (patch.object(history, "scan", return_value=self.snap) as scan,
              patch.object(disk, "restore") as restore, patch.object(disk, "save") as publish):
            self.store.capture(self.root)
        self.assertIsNone(scan.call_args.kwargs["journal"])
        restore.assert_not_called()
        publish.assert_not_called()

    def test_linked_path_is_neither_loaded_nor_replaced(self):
        self.save()
        original = self.path.read_bytes()
        linked = self.store.directory.parent / "link"
        os.link(self.path, linked)
        with patch.object(disk, "_dpapi", side_effect=AssertionError):
            self.assertIsNone(self.restore())
            self.save()
        self.assertTrue(os.path.samefile(linked, self.path))
        self.assertEqual(linked.read_bytes(), original)

    def test_interrupted_replace_keeps_previous_file(self):
        self.save()
        original = self.path.read_bytes()
        def cancelled():
            return bool(list(self.store.directory.glob("usn-*.tmp")))

        disk.save(self.store, self.root, self.run, self.at, cancelled)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(list(self.store.directory.glob("usn-*.tmp")))

    def test_pressure_after_restore_keeps_checkpoint_reusable(self):
        self.save()
        original = self.path.read_bytes()
        cache = usn.Cache()
        with (patch.object(cache, "begin", side_effect=scanning.MemoryPressure()),
              patch.object(usn.io, "drive_type", return_value=3),
              self.assertRaises(scanning.MemoryPressure)):
            self.store.capture(self.root, stop=object(), cache=cache)
        self.assertIsNotNone(cache.last)
        cache.release_saved()
        self.assertIsNone(cache.last)
        self.assertTrue(cache.restore_pending)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertIsNotNone(self.restore())

    def test_old_encrypted_cache_requires_verification_after_restart(self):
        self.run.full_wall -= 12 * 3600
        self.run.verified_age = 11 * 3600
        self.save()
        cache = usn.Cache()
        cache.last = self.restore()
        with patch.object(usn, "Journal") as factory, patch.object(usn.io, "drive_type", return_value=3):
            journal = factory.return_value.__enter__.return_value
            journal.query.return_value = usn.Cursor(41, 110, 230)
            run = cache.begin(self.root, self.info, running)
            self.assertTrue(run.verify)
            self.assertEqual(run.full_wall, self.run.full_wall)
            self.assertIn(98, run.dirty)
            journal.query.return_value = usn.Cursor(41, 201, 230)
            full = cache.begin(self.root, self.info, running)
            self.assertFalse(full.verify)
            self.assertIsNone(full.source)

    def test_real_cache_begin_validates_continuity_after_restore(self):
        self.save()
        with patch.object(usn, "Journal") as factory:
            journal = factory.return_value.__enter__.return_value
            for cursor, expected in [(usn.Cursor(41, 110, 230), True),
                                     (usn.Cursor(41, 210, 230), False),
                                     (usn.Cursor(51, 101, 230), False)]:
                journal.query.return_value = cursor
                cache = usn.Cache()
                cache.last = self.restore()
                result = cache.begin(self.root, self.info, running)
                self.assertEqual(result.source is not None, expected)
                self.assertEqual(journal.read.call_args.args[1], 200 if expected else cursor.first)
