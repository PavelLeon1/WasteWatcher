import os
from pathlib import Path
import stat
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from watcher import history, monitor, platform_io, scanning, usn


def page(*rows, end=200):
    return struct.pack("<q", end) + b"".join(rows)


def change(number=100, reason=1, major=2):
    if major == 2:
        return usn.V2.pack(64, 2, 0, 7, 11, number, 0, reason, 0, 0, 0, 0, 0) + bytes(4)
    return usn.V3.pack(80, 3, 0, 7, 0, 11, 0, number, 0, reason, 0, 0, 0, 0, 0) + bytes(4)


class JournalTests(unittest.TestCase):
    def test_verification_requires_matching_file_identity_allocation_and_type(self):
        entry = usn.accounting.DirectoryEntry()
        entry.file_id, entry.length, entry.allocated = 123, 1234, 4096
        entry.times[2] = 116444736000000000
        values = (1234, 4096, 1, 0)
        self.assertTrue(usn._matches_entry(entry, 123, values))
        self.assertFalse(usn._matches_entry(entry, 124, values))
        for changed in [(1235, 4096, 1, 0), (1234, 8192, 1, 0), (1234, 4096, 2, 0),
                        (1234, 4096, 1, 1)]:
            self.assertFalse(usn._matches_entry(entry, 123, changed))
        for attr in (stat.FILE_ATTRIBUTE_COMPRESSED, stat.FILE_ATTRIBUTE_SPARSE_FILE,
                     stat.FILE_ATTRIBUTE_REPARSE_POINT, stat.FILE_ATTRIBUTE_DIRECTORY):
            entry.attrs = attr
            self.assertFalse(usn._matches_entry(entry, 123, values))
        entry.attrs = stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT
        self.assertFalse(usn._matches_entry(entry, 0, None))

    def test_unnamed_records_and_close_boundary(self):
        for major in [2, 3]:
            with self.subTest(version=major):
                opened, dirty = set(), set()
                raw = page(change(100, 1, major), change(160, usn.CLOSE, major))
                self.assertEqual(usn.parse_page(raw, 100, 160, opened, dirty), 160)
                self.assertEqual(dirty, {7, 11})
                self.assertEqual(opened, {7})
                usn.parse_page(page(change(160, usn.CLOSE, major)), 160, 200, opened, dirty)
                self.assertFalse(opened)

    def test_invalid_page_cannot_certify_unchanged_files(self):
        wide = bytearray(change(major=3))
        wide[16] = 1
        for raw in [b"", page(), page(end=100), page(b"bad"), page(change()[:-1]), page(change(99)),
                    page(change(), change()), page(bytes(64)), page(wide),
                    page(struct.pack("<IHH", 64, 4, 0) + bytes(56))]:
            with self.subTest(size=len(raw)), self.assertRaises(usn.InvalidJournal):
                usn.parse_page(raw, 100, 200, set(), set())

    def test_reset_gap_and_rewind(self):
        old = usn.Cursor(1, 0, 100)
        self.assertTrue(usn.Cursor(1, 100, 170).covers(old))
        for new in [usn.Cursor(2, 0, 170), usn.Cursor(1, 101, 170), usn.Cursor(1, 0, 99)]:
            self.assertFalse(new.covers(old))

    def test_journal_limits_and_cancel_before_read(self):
        journal = usn.Journal(None)
        with patch.object(journal, "call") as call:
            for start in [-1, 0, usn.MAX_RANGE + 2]:
                with self.assertRaises(usn.InvalidJournal):
                    journal.read(usn.Cursor(1, 0, usn.MAX_RANGE + 1), start, set(), set(), lambda: False)
            with self.assertRaises(scanning.Cancelled):
                journal.read(usn.Cursor(1, 0, 100), 0, set(), set(), lambda: True)
            call.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows power status")
    def test_desktop_and_unknown_power(self):
        for ac, battery, maximum in [(255, 128, True), (1, 9, True), (255, 255, False), (0, 1, False)]:
            def read(ptr):
                ptr._obj.ac, ptr._obj.battery, ptr._obj.saver = ac, battery, 1
                return True

            def times(idle, kernel, user):
                idle._obj.dwLowDateTime = 10
                kernel._obj.dwLowDateTime = 30
                user._obj.dwLowDateTime = 20
                return True

            with (patch.object(platform_io, "power_status", side_effect=read),
                  patch.object(platform_io, "system_times", side_effect=times)):
                self.assertEqual(platform_io.load_sample(maximum_on_ac=True),
                                 (10, 50, True) if maximum else None)
                self.assertIsNone(platform_io.load_sample())

    def test_no_wait_on_mains_and_recheck_after_unplug(self):
        stop = threading.Event()
        with (patch.object(scanning, "load_sample", side_effect=[(1, 1, True), (2, 50, True), None]),
              patch.object(stop, "wait", return_value=False) as wait,
              patch("watcher.scanning.time.monotonic", side_effect=[0, 1, 1, 2, 2]),
              patch("watcher.scanning.time.thread_time", side_effect=[0, 1, 1, 2, 2])):
            pace = scanning.BackgroundPace(stop, "auto")
            for _ in range(32):
                pace.checkpoint()
            wait.assert_not_called()
            self.assertEqual(pace.budget, 1)
            for _ in range(32):
                pace.checkpoint()
            wait.assert_called_once()
            self.assertEqual(pace.budget, .25)


class IncrementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=history.PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "scope"
        self.private = Path(tmp.name) / "data"
        for name in ("Cache", "папка", "ещё", "пусто"):
            (self.root / name).mkdir(parents=True)
        self.a = self.root / "Cache" / "тест"
        self.b = self.root / "папка" / "file"
        self.a.write_bytes(b"a" * 1048576)
        self.b.write_bytes(b"b" * 8192)
        self.info = self.root.stat()

    def run_state(self, previous=None):
        return usn.Pass((self.info.st_dev, self.info.st_ino), usn.Cursor(1, 0, 100), previous,
                        time.monotonic(), usn.CACHE_LIMIT)

    def capture(self, state=None):
        return scanning.scan(self.root, self.private, journal=state)

    def check_equal(self, first, second):
        for field in ("root", "volume", "folders", "holes", "single_index", "hard_links",
                      "largest", "recent", "candidates", "package_bytes", "extra_allocations"):
            self.assertEqual(getattr(first, field), getattr(second, field), field)

    def test_reuse_and_open_file_remeasurement(self):
        base = self.run_state()
        original = self.capture(base)
        unchanged = self.run_state(base)
        with patch.object(scanning, "file_measure", side_effect=AssertionError):
            self.check_equal(original, self.capture(unchanged))
        self.assertEqual(unchanged.reused_files, 2)
        unchanged.opened.add(self.a.stat().st_ino)
        self.a.write_bytes(b"updated")
        update = self.run_state(unchanged)
        self.check_equal(self.capture(update), self.capture())
        self.assertEqual(update.reused_files, 1)

    def verified_pass(self, previous, age=usn.VERIFY_AFTER):
        return usn.Pass(previous.identity, previous.cursor, previous, time.monotonic(),
                        usn.CACHE_LIMIT, age=age)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_verification_propagates_memory_pressure_without_reuse(self):
        base = self.run_state()
        self.capture(base)
        checked = self.verified_pass(base)

        def interrupt():
            raise scanning.MemoryPressure()

        with self.assertRaises(scanning.MemoryPressure):
            checked.lookup(self.a.parent.lstat(), self.a.parent, interrupt)
        self.assertEqual(checked.reused, 0)
        self.assertEqual(base.verified_age, 0)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_verified_walk_detects_changes_even_without_dirty_ids(self):
        base = self.run_state()
        original = self.capture(base)
        checked = self.verified_pass(base)
        self.check_equal(self.capture(checked), original)
        self.assertGreater(checked.checked, 0)
        self.assertGreater(checked.reused_files, 0)
        # Обычный mtime каталога не обязан меняться при перезаписи данных файла.
        info = self.a.parent.stat()
        self.a.write_bytes(b"small")
        os.utime(self.a.parent, ns=(info.st_atime_ns, info.st_mtime_ns))
        update = self.verified_pass(base)
        result = self.capture(update)
        self.check_equal(result, self.capture())
        self.assertGreater(update.rechecked, 0)
        self.assertLess(update.reused_files, checked.reused_files)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_verified_fallback_handles_links_and_listing_failure(self):
        os.link(self.a, self.root / "ещё" / "link")
        base = self.run_state()
        self.capture(base)
        checked = self.verified_pass(base)
        self.check_equal(self.capture(checked), self.capture())
        self.assertEqual(checked.reused_files, 1)
        with patch.object(usn.accounting, "directory_handle", side_effect=PermissionError()):
            denied = self.verified_pass(base)
            self.check_equal(self.capture(denied), self.capture())
            self.assertEqual(denied.reused_files, 0)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_checked_pass_refresh_window_does_not_move_full_deadline(self):
        base = self.run_state()
        self.capture(base)
        verified = self.verified_pass(base)
        self.capture(verified)
        self.assertFalse(self.verified_pass(verified, 2*usn.VERIFY_AFTER - 1).verify)
        again = self.verified_pass(verified, 2*usn.VERIFY_AFTER)
        self.assertTrue(again.verify)
        self.assertEqual((again.full_wall, again.full_at), (base.full_wall, base.full_at))

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_adaptive_limits_and_fresh_open_file_state(self):
        cache = usn.Cache()
        old = self.run_state()
        self.capture(old)
        cache.last = old
        old.opened.add(111)
        root = Path(self.root.anchor)
        with patch.object(usn, "Journal") as factory, patch.object(usn.io, "drive_type", return_value=3):
            journal = factory.return_value.__enter__.return_value
            journal.query.return_value = usn.Cursor(1, 0, old.cursor.end + usn.EXTENDED_RANGE)
            self.assertFalse(cache.begin(root, self.info, lambda: False).verify)
            old.full_at -= usn.VERIFY_AFTER
            checked = cache.begin(root, self.info, lambda: False)
            self.assertTrue(checked.verify)
            self.assertIn(111, checked.dirty)
            journal.query.return_value = usn.Cursor(1, 0, old.cursor.end + usn.EXTENDED_RANGE + 1)
            self.assertIsNone(cache.begin(root, self.info, lambda: False).source)
            self.assertEqual(journal.read.call_args.args[1], 0)
            journal.query.return_value = usn.Cursor(1, 0, old.cursor.end + 1)
            def read(cursor, start, opened, dirty, cancelled):
                if dirty is not None:
                    dirty.update((112, 113))
                else:
                    opened.add(114)
            journal.read.side_effect = read
            with patch.object(usn, "EXTENDED_IDS", 2):
                full = cache.begin(root, self.info, lambda: False)
                self.assertIsNone(full.source)
                self.assertEqual(full.opened, {114})
            old.full_wall -= usn.MAX_AGE
            self.assertIsNone(cache.begin(root, self.info, lambda: False).source)

    def test_hard_link_in_another_folder_and_rename(self):
        other = self.root / "ещё" / "alias"
        os.link(self.a, other)
        base = self.run_state()
        self.capture(base)
        update = self.run_state(base)
        self.a.write_bytes(b"new")
        update.dirty.update([self.a.stat().st_ino, self.a.parent.stat().st_ino])
        self.check_equal(self.capture(update), self.capture())
        self.assertEqual(update.reused_files, 1)
        before = self.b.stat().st_ino
        changed = self.run_state(update)
        self.b.rename(self.root / "пусто" / "moved")
        changed.dirty.update([before, self.b.parent.stat().st_ino, (self.root / "пусто").stat().st_ino])
        self.check_equal(self.capture(changed), self.capture())

    def test_skip_not_cached_and_limit(self):
        base = self.run_state()
        with patch.object(scanning, "file_measure", side_effect=PermissionError):
            self.assertTrue(self.capture(base).holes)
        self.assertNotIn(self.a.parent.stat().st_ino, base.rows)
        next_run = self.run_state(base)
        next_run.limit = 1
        self.check_equal(self.capture(next_run), self.capture())
        self.assertFalse(next_run.rows)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_run_rejects_stale_cache_even_if_directory_timestamps_match(self):
        cache = usn.Cache()
        old = self.run_state()
        self.capture(old)
        cache.last = old
        root = Path(self.root.anchor)
        with patch.object(usn.io, "drive_type", return_value=3), patch.object(usn, "Journal") as factory:
            journal = factory.return_value.__enter__.return_value
            for cursor in [usn.Cursor(2, 0, 150), usn.Cursor(1, 110, 150), usn.Cursor(1, 0, 95)]:
                journal.query.return_value = cursor
                fresh = cache.begin(root, self.info, lambda: False)
                self.assertFalse(fresh.source)
                self.assertEqual(journal.read.call_args.args[1], cursor.first)
            old.full_at -= usn.MAX_AGE
            journal.query.return_value = usn.Cursor(1, 0, 120)
            self.assertFalse(cache.begin(root, self.info, lambda: False).source)
            journal.query.side_effect = PermissionError()
            self.assertIsNone(cache.begin(root, self.info, lambda: False))
            self.assertIsNone(cache.last)

    def test_gap_during_scan_restarts_and_failed_save_cannot_advance(self):
        store = history.History(self.private)
        cache = usn.Cache()
        baseline = self.run_state()
        self.capture(baseline)
        cache.last = baseline
        updated = self.run_state(baseline)
        with (patch.object(cache, "begin", return_value=updated),
              patch.object(updated, "finish", return_value=False),
              patch.object(history, "scan", wraps=scanning.scan) as scans):
            self.check_equal(store.capture(self.root, cache=cache), self.capture())
            self.assertEqual(scans.call_count, 2)
            self.assertIsNone(cache.last)
        cache.last = baseline
        with (patch.object(cache, "begin", return_value=self.run_state(baseline)),
              patch.object(usn.Pass, "finish", return_value=True),
              patch.object(store, "save", side_effect=OSError), self.assertRaises(OSError)):
            store.capture(self.root, cache=cache)
        self.assertIs(cache.last, baseline)

    def test_worker_commits_new_index_and_manual_capture_is_independent(self):
        store = history.History(self.private)
        stop, cache = threading.Event(), usn.Cache()
        baseline = self.run_state()
        with (patch.object(cache, "begin", return_value=baseline),
              patch.object(usn.Pass, "finish", return_value=True)):
            monitor.background_capture(store, self.root, stop, cache=cache)
        self.assertIs(cache.last, baseline)
        update = self.run_state(baseline)
        self.a.write_bytes(b"changed")
        update.dirty.add(self.a.stat().st_ino)
        with (patch.object(cache, "begin", return_value=update),
              patch.object(usn.Pass, "finish", return_value=True)):
            auto = monitor.background_capture(store, self.root, stop, cache=cache)
        self.assertIs(cache.last, update)
        self.assertEqual(update.reused_files, 1)
        with patch.object(scanning, "file_measure", wraps=platform_io.file_measure) as measure:
            manual = store.capture(self.root)
        self.assertEqual(measure.call_count, 2)
        self.check_equal(auto, manual)
        keys = store.index(self.root, str(self.info.st_dev))
        self.assertEqual(len(keys), 3)
        self.check_equal(store.load(keys[1][0]), store.load(keys[2][0]))

    @unittest.skipUnless(os.name == "nt", "NTFS")
    def test_live_unprivileged_journal_matches_private_fixture(self):
        anchor = Path(self.root.anchor)
        try:
            with usn.Journal(anchor) as journal:
                start = journal.query()
        except (OSError, usn.InvalidJournal) as error:
            self.skipTest(type(error).__name__)
        base = self.run_state()
        self.capture(base)
        update = self.run_state(base)
        self.a.write_bytes(b"changed")
        self.b.rename(self.root / "ещё" / "moved")
        with usn.Journal(anchor) as journal:
            now = journal.query()
            self.assertTrue(now.covers(start))
            journal.read(now, start.end, update.opened, update.dirty, lambda: False)
        self.assertIn(self.a.stat().st_ino, update.dirty)
        self.assertIn(self.b.parent.stat().st_ino, update.dirty)
        self.check_equal(self.capture(update), self.capture())
