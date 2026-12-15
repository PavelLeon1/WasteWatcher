import hashlib
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

from watcher import platform_io
from watcher.history import Busy, History, PROJECT, exclusive
from watcher.monitor import DROP, due, monitor
from watcher.scanning import BackgroundPace, Cancelled, SHARED, Snapshot, ancestors, compare, scan, subtree_sizes
from watcher.views import bounds, change_tree, file_differences, file_kind, folder_changes, observation_summary, skip_group, tiles


class Sandbox(unittest.TestCase):
    def setUp(self):
        parent = PROJECT / "tmp"
        parent.mkdir(exist_ok=True)
        # Every test owns only a newly created directory below the project.
        self.tmp = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "drive"
        self.root.mkdir()
        self.db = History(self.base / "state")

    def capture(self):
        return self.db.capture(self.root)

    def test_change_map_handles_offsets_and_lost_access(self):
        old = Snapshot("C:/", "volume", 1, folders={".":[0,0,0], "A":[0,50,1], "A/B":[0,40,1], "hidden":[0,300,1]})
        new = Snapshot("C:/", "volume", 2, folders={".":[0,0,0], "A":[0,70,1], "A/B":[0,20,1]},
                       holes={"hidden":{"tree:нет доступа":1}})
        totals, direct, movement = folder_changes(old, new)
        self.assertEqual(movement["."], [20,20])
        self.assertEqual(movement["A"], [20,20])
        self.assertEqual(totals["A"], [90,90])
        self.assertNotIn("hidden", direct)
        self.assertEqual(skip_group("нет доступа"), "Нет доступа")

    def test_recent_history_is_bounded_and_reads_old_snapshots(self):
        for i in range(202):
            (self.root / f"file-{i:03}").touch()
        mib = 1024**2
        def sizes(path, info):
            n = int(path.name[-3:])
            return (n+1)*mib, (n+1)*mib, None
        special = self.root / "file-000"
        os.utime(special, (time.time()+60, time.time()+60))
        with patch("watcher.scanning.file_measure", side_effect=sizes):
            snap = self.capture()
        self.assertEqual(len(snap.recent), 200)
        self.assertNotIn(special.name, [p for _,p,_ in snap.largest])
        self.assertEqual(dict(snap.recent)[special.name], mib)
        saved = self.db.load(self.db.index(self.root,snap.volume)[-1][0])
        self.assertEqual(dict(saved.recent), dict(snap.recent))
        legacy = dict(snap.data())
        legacy.pop("recent")
        old = Snapshot(**legacy)
        self.assertIn((special.name,None,mib), file_differences(old,saved))
        saved.recent = [(special.name, 2*mib)]
        self.assertIn((special.name,mib,2*mib), file_differences(snap,saved))

    def test_file_purpose_uses_full_scan_root(self):
        self.assertEqual(file_kind("C:/Windows", "Installer/a.msi"), "Компонент Windows")
        self.assertEqual(file_kind("C:/Program Files", "WSL/system.vhd"), "Компонент программы")
        self.assertEqual(file_kind("C:/Users/Me", ".cache/model"), "Кэш приложения")
        self.assertEqual(file_kind("C:/Users/Me", "Downloads/setup.exe"), "Возможный установщик")
        self.assertEqual(file_kind("C:/Users/Me/AppData", "Local/Codex/bin/codex.exe"), "Исполняемый файл")

    def test_pacing_wait_is_interruptible(self):
        stop = MagicMock()
        stop.wait.return_value = True
        with patch("watcher.scanning.time.monotonic", side_effect=[0,0.04]), patch("watcher.scanning.time.thread_time", side_effect=[0,0.03]):
            pace = BackgroundPace(stop)
            with self.assertRaises(Cancelled):
                for _ in range(32):
                    pace.checkpoint()
            self.assertAlmostEqual(stop.wait.call_args.args[0],0.08)

    def test_end_to_end_and_immutable_input(self):
        folder = self.root / "AppData" / "Cache"
        folder.mkdir(parents=True)
        keep = folder / "keep.bin"
        keep.write_bytes(os.urandom(8192))
        def fingerprint():
            info = keep.stat()
            return info.st_size, info.st_mtime_ns, hashlib.sha256(keep.read_bytes()).digest()
        original = fingerprint()
        baseline = self.capture()
        added = folder / "video.bin"
        added.write_bytes(os.urandom(65536))
        latest = self.capture()
        logical, allocated, _ = platform_io.file_measure(added, added.lstat())
        self.assertEqual(logical, 65536)
        self.assertGreater(allocated, 0)
        reopened = History(self.db.directory)
        index = reopened.index(self.root, latest.volume)
        self.assertEqual(len(index), 2)
        rows = compare(reopened.load(index[0][0]), reopened.load(index[1][0]))
        self.assertEqual([(row[0], row[3]) for row in rows], [("AppData/Cache", allocated)])
        self.assertEqual(subtree_sizes(latest)["AppData"] - subtree_sizes(baseline)["AppData"], allocated)
        self.assertEqual(original, fingerprint())
        self.assertEqual(latest.candidates[0][3], "Файл в каталоге кэша")
        self.assertEqual(len(reopened.timeline(self.root, latest.volume, 0, time.time())), 2)

    def test_inaccessible_branch_and_direct_file(self):
        closed = self.root / "closed"
        closed.mkdir()
        (closed / "file").write_bytes(b"k" * 8192)
        (self.root / "denied").write_bytes(b"t" * 8192)
        first = self.capture()
        real_scan, real_measure = os.scandir, platform_io.file_measure
        def denied_dir(path):
            if Path(path) == closed:
                raise PermissionError()
            return real_scan(path)
        def denied_file(path, info):
            if path.name == "denied":
                raise PermissionError()
            return real_measure(path, info)
        with patch("watcher.scanning.os.scandir", side_effect=denied_dir), patch("watcher.scanning.file_measure", side_effect=denied_file):
            last = self.capture()
        self.assertEqual(last.holes["closed"]["tree:нет доступа"], 1)
        self.assertEqual(last.holes["."]["files:нет доступа"], 1)
        self.assertEqual(compare(first, last), [])
        self.assertEqual(compare(last, first), [])

    def test_hardlinks(self):
        source = self.root / "source"
        source.write_bytes(b"h" * 65536)
        os.link(source, self.root / "second")
        snap = self.capture()
        self.assertEqual(snap.folders[SHARED][:3], [65536, platform_io.file_measure(source, source.stat())[1], 1])
        self.assertEqual(sum(row[2] for row in snap.folders.values()), 1)

    def test_directory_link_and_linked_root(self):
        other = self.base / "neighbour"
        other.mkdir()
        (other / "hidden").write_bytes(b"s" * 20000)
        link = self.root / "outside"
        if os.name == "nt":
            # Create a junction exclusively between this test's two owned paths.
            result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(other)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            link.symlink_to(other, target_is_directory=True)
        snap = self.capture()
        self.assertIn("outside", snap.holes)
        self.assertEqual(snap.largest, [])
        with self.assertRaises(ValueError):
            scan(link, self.db.directory)
        self.assertTrue((other / "hidden").exists())

    def test_exclude_state_and_reject_foreign_state(self):
        all_files = scan(self.base, self.db.directory)
        self.assertIn("state", all_files.holes)
        self.assertFalse(any("history.sqlite3" in row[1] for row in all_files.largest))
        with self.assertRaises(ValueError):
            History(self.root)
        with self.assertRaises(ValueError):
            self.db.capture(self.db.directory)

    def test_lock_cancel_retry_and_transaction(self):
        snap = self.capture()
        with exclusive(self.db.directory / "scan.lock"), self.assertRaises(Busy):
            self.capture()
        with self.assertRaises(Cancelled):
            self.db.capture(self.root, lambda: True)
        self.assertEqual(len(self.db.index(self.root, snap.volume)), 1)
        self.capture()
        self.assertEqual(len(self.db.index(self.root, snap.volume)), 2)

    def test_cancel_during_scan(self):
        (self.root / "one").write_bytes(b"fixture")
        stop = threading.Event()
        with self.assertRaises(Cancelled):
            self.db.capture(self.root, stop.is_set, lambda n, d: stop.set())
        self.assertEqual(self.db.index(self.root, str(self.root.stat().st_dev)), [])
        self.assertEqual((self.root / "one").read_bytes(), b"fixture")

    def test_failed_save_restores_previous_snapshot_and_samples(self):
        original = self.capture()
        with self.db.connection() as db:
            db.execute("""CREATE TRIGGER simulate_disk_error BEFORE INSERT ON samples
                          BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        later = Snapshot(original.root, original.volume, original.started, original.finished + 31 * 86400)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.save(later)
        with self.db.connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT at FROM samples").fetchall(), [(original.finished,)])
        index = self.db.index(self.root, original.volume)
        self.assertEqual([at for _, at in index], [original.finished])
        self.assertEqual(self.db.load(index[0][0]).data(), original.data())

    def test_restart_after_writer_exits_during_snapshot_transaction(self):
        original = self.capture()
        # Exit the fixture's child process after the snapshot row has been written
        # and before the associated sample can be inserted or the transaction committed.
        child = """
import os, sys
from contextlib import contextmanager
from watcher.history import History
history = History(sys.argv[1])
connect = history.connection
@contextmanager
def interruptible():
    with connect() as db:
        db.create_function("interrupt_save", 0, lambda: os._exit(73))
        db.execute("CREATE TEMP TRIGGER interrupted BEFORE INSERT ON samples BEGIN SELECT interrupt_save(); END")
        yield db
history.connection = interruptible
history.capture(sys.argv[2])
"""
        result = subprocess.run([sys.executable, "-c", child, str(self.db.directory), str(self.root)],
                                cwd=PROJECT, timeout=15, capture_output=True)
        self.assertEqual(result.returncode, 73, result.stderr)
        reopened = History(self.db.directory)
        self.assertEqual(len(reopened.index(self.root, original.volume)), 1)
        with reopened.connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT at FROM samples").fetchall(), [(original.finished,)])
        reopened.capture(self.root)
        self.assertEqual(len(reopened.index(self.root, original.volume)), 2)

    def test_refuse_linked_storage_sidecar(self):
        foreign = self.root / "important.txt"
        foreign.write_bytes(b"unchanged")
        os.link(foreign, self.db.directory / "history.sqlite3-journal")
        with self.assertRaises(ValueError):
            self.db.sample(self.root, "test-volume", time.time(), 1)
        self.assertEqual(foreign.read_bytes(), b"unchanged")

    def test_incompatible_scans(self):
        first, second = self.capture(), self.capture()
        second.volume = "another disk"
        with self.assertRaises(ValueError):
            compare(first, second)

    def test_cli_capture_and_restart(self):
        import analyzer
        with patch("watcher.storage.open_history", return_value=self.db), patch("watcher.history.setup_log"), redirect_stdout(io.StringIO()):
            self.assertEqual(analyzer.main(["--scan", str(self.root)]), 0)
            self.assertEqual(analyzer.main(["--scan", str(self.root)]), 0)
        self.assertEqual(len(History(self.db.directory).index(self.root, str(self.root.stat().st_dev))), 2)

    @unittest.skipUnless(os.name == "nt", "Windows startup")
    def test_startup_is_opt_in_and_scoped(self):
        from watcher.monitor import command, set_startup
        registry = MagicMock()
        with patch("watcher.monitor.startup_value", return_value=""), patch.dict("sys.modules", winreg=registry):
            set_startup(self.root, True)
            self.assertEqual(registry.SetValueEx.call_args.args[-1], subprocess.list2cmdline([*command(self.root), "--after-login"]))
            registry.DeleteValue.assert_not_called()
        with patch("watcher.monitor.startup_value", return_value="another program"), self.assertRaises(ValueError):
            set_startup(self.root, False)
        with patch("watcher.monitor.startup_value", return_value=subprocess.list2cmdline(command(self.root))), patch.dict("sys.modules", winreg=registry):
            set_startup(self.root, False)
            self.assertEqual(registry.DeleteValue.call_args.args[-1], "WasteWatcher")

    @unittest.skipUnless(os.name == "nt", "NTFS sparse file")
    def test_sparse_allocation(self):
        import ctypes
        import msvcrt
        from ctypes import wintypes
        sparse = self.root / "sparse-test"
        with sparse.open("xb") as file:
            mark = platform_io.kernel.DeviceIoControl
            mark.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                             wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
            result = wintypes.DWORD()
            self.assertTrue(mark(msvcrt.get_osfhandle(file.fileno()), 0x900C4, None, 0,
                                 None, 0, ctypes.byref(result), None))
            file.seek(8 * 1024 * 1024)
            file.write(b"x")
        snap = self.capture()
        logical, allocated, count = snap.folders["."]
        self.assertEqual(logical, 8 * 1024 * 1024 + 1)
        self.assertLess(allocated, logical)

    def test_retention(self):
        snap = self.capture()
        now = time.time()
        older_day = time.mktime((*time.localtime(now - 4 * 86400)[:3], 12, 0, 0, 0, 0, -1))
        for at in (now - 40 * 86400, older_day - 1, older_day):
            snap.finished = at
            self.db.save(snap)
        snap.finished = now
        self.db.save(snap)
        dates = [at for _, at in self.db.index(self.root, snap.volume)]
        self.assertNotIn(now - 40 * 86400, dates)
        self.assertIn(older_day, dates)
        self.assertNotIn(older_day - 1, dates)

    def test_monitor_saves_and_stops(self):
        stop = threading.Event()
        worker = threading.Thread(target=monitor, args=(self.db, self.root, stop))
        worker.start()
        try:
            until = time.monotonic() + 10
            volume = str(self.root.stat().st_dev)
            while not self.db.index(self.root, volume) and time.monotonic() < until:
                time.sleep(.05)
            self.assertTrue(self.db.index(self.root, volume))
            self.assertEqual(self.db.monitor_state()[0], str(self.root))
            with self.assertRaises(Busy):
                monitor(self.db, self.root, threading.Event())
            self.db.stop_monitor()
            worker.join(7)
            self.assertFalse(worker.is_alive())
            self.assertIsNone(self.db.monitor_state())
        finally:
            stop.set()
            worker.join(5)

    def test_login_delay_samples_space_and_idle_releases_snapshot(self):
        stop = threading.Event()
        first_sample = threading.Event()
        completed = threading.Event()
        refs = []
        capture, sample, note = self.db.capture, self.db.sample, self.db.note

        def remember_capture(*args, **kwargs):
            snap = capture(*args, **kwargs)
            refs.append(weakref.ref(snap))
            return snap

        def record_sample(*args):
            sample(*args)
            first_sample.set()

        def record_note(text):
            note(text)
            if text == "снимок готов":
                completed.set()

        with patch.object(self.db, "capture", remember_capture), patch.object(self.db, "sample", record_sample), \
             patch.object(self.db, "note", record_note), patch("watcher.monitor.LOGIN_DELAY", 1), \
             patch("watcher.monitor.POLL_SECONDS", 1):
            worker = threading.Thread(target=monitor, args=(self.db, self.root, stop), kwargs={"login": True})
            worker.start()
            try:
                self.assertTrue(first_sample.wait(3))
                self.assertFalse(refs)
                self.assertTrue(completed.wait(10))
                deadline = time.monotonic() + 2
                while refs[0]() is not None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertIsNone(refs[0]())
            finally:
                stop.set()
                worker.join(5)

    @unittest.skipUnless(os.name == "nt", "Windows notifications")
    def test_change_notification(self):
        signal = platform_io.ChangeSignal(self.root)
        try:
            self.assertIsNotNone(signal.handle)
            (self.root / "event.txt").write_text("test", encoding="utf-8")
            until = time.monotonic() + 3
            while time.monotonic() < until:
                if signal.changed():
                    break
                time.sleep(.02)
            else:
                self.fail("No directory notification")
        finally:
            signal.close()

    def test_periods_map_and_scheduler(self):
        with self.assertRaises(ValueError):
            bounds("Свой период", "2026-11-10", "2026-11-09")
        self.assertEqual(list(ancestors("a/b")), ["a/b", "a", "."])
        tree, direct = change_tree([("a/b", 4, 7, 3), ("a", 5, 6, 1)])
        self.assertEqual(tree["."], [9, 13])
        boxes = list(tiles([("a", 6), ("b", 4)], 0, 0, 50, 20))
        self.assertEqual(sum(w*h for _, (_,_,w,h) in boxes), 1000)
        self.assertFalse(due(299, 0, DROP, 0, True))
        self.assertTrue(due(300, 0, DROP, 0, False))
        self.assertTrue(due(300, 0, 10, 10, True))
        self.assertTrue(due(3600, 0, 10, 10, False))

    @unittest.skipUnless(os.name == "nt", "Windows uptime")
    def test_boot_period_and_loss_between_observations(self):
        with patch("watcher.platform_io.tick_count", return_value=123_000):
            first, now = bounds("С запуска Windows")
        self.assertAlmostEqual(now - first, 123)
        self.assertAlmostEqual(now, time.time(), delta=2)
        m = 1024**2
        gaps, note = observation_summary([(100, 90*m), (160, 87*m), (600, 30*m), (660, 29*m)], boot=50)
        self.assertEqual(gaps, {600})
        self.assertIn("3.0 МиБ", note)
        self.assertIn("57.0 МиБ", note)
        self.assertIn("Точное время изменения неизвестно", note)
        self.assertIn("Запуск Windows", note)
        self.assertIn("нет замеров", observation_summary([], boot=50)[1])
