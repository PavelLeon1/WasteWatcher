import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from watcher import storage
from watcher.history import History, PROJECT, UnconfirmedWrite
from watcher.monitor import background_capture, monitor
from watcher.platform_io import monitor_running, monitor_stop, signal_monitor
from watcher.recovery import StorageOffline, retry, transient
from watcher.scanning import Cancelled


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "test-drive"
        self.root.mkdir()
        self.history = History(self.base / "state", timeout=.03)
        self.stop = threading.Event()

    def test_only_transient_errors_retry(self):
        for error in (ValueError("foreign"), PermissionError("access"),
                      sqlite3.OperationalError("disk I/O error"), sqlite3.IntegrityError()):
            with self.subTest(error=error), patch.object(self.stop, "wait") as wait:
                with self.assertRaises(type(error)):
                    retry(self.stop, "storage", self._fail, error, startup=True)
                wait.assert_not_called()
        self.assertFalse(transient(StorageOffline(), False))
        self.assertTrue(transient(sqlite3.OperationalError("database is locked"), False))
        self.assertTrue(transient(sqlite3.OperationalError("database table is locked: monitor"), False))

    @staticmethod
    def _fail(error):
        raise error

    def test_startup_wait_is_cancellable_capped_and_redacted(self):
        waits = []

        def wait(delay):
            waits.append(delay)
            return len(waits) == 10

        with patch.object(self.stop, "wait", wait), self.assertLogs("wastewatcher") as logs:
            with self.assertRaises(Cancelled):
                retry(self.stop, "storage", self._fail, StorageOffline("private-folder"), startup=True)
        self.assertEqual(waits, [1, 2, 4, 8, 16, 32, 60, 60, 60, 60])
        self.assertEqual(len(logs.output), 3)
        self.assertNotIn("private-folder", str(logs.output))

    def test_missing_storage_recovers_original_history_only(self):
        old = self.history.capture(self.root)
        directory = self.history.directory
        offline = directory.rename(self.base / "offline")

        def restore(delay):
            self.assertFalse(directory.exists())
            offline.rename(directory)
            return False

        with patch.object(self.stop, "wait", restore), self.assertLogs("wastewatcher") as logs:
            restored = retry(self.stop, "storage", storage.open_location, directory, True, startup=True)
        self.assertIn("recovered stage=storage", str(logs.output))
        self.assertEqual(restored.index(self.root, old.volume), [(1, old.finished)])
        other = self.base / "foreign"
        other.mkdir()
        with self.assertRaises(ValueError), patch.object(self.stop, "wait", side_effect=AssertionError):
            retry(self.stop, "storage", storage.open_location, other, True, startup=True)
        self.assertFalse(list(other.iterdir()))

    def test_busy_commit_retries_once_without_second_scan_or_duplicate_sample(self):
        # A reader lets the inserts run but makes COMMIT fail. The next
        # attempt must start from a rolled-back transaction.
        reader = sqlite3.connect(self.history.path)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM snaps").fetchone()
        from watcher.history import scan
        with patch("watcher.history.scan", wraps=scan) as scans, \
                patch.object(self.stop, "wait", side_effect=lambda delay: reader.rollback()) as waits, \
                self.assertLogs("wastewatcher") as logs:
            snap = background_capture(self.history, self.root, self.stop)
        self.assertEqual(scans.call_count, 1)
        waits.assert_called_once_with(1)
        self.assertIn("recovered stage=snapshot", str(logs.output))
        with self.history.connection() as db:
            self.assertEqual(db.execute("SELECT at FROM snaps").fetchall(), [(snap.finished,)])
            self.assertEqual(db.execute("SELECT at FROM samples").fetchall(), [(snap.finished,)])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_locked_state_sample_and_heartbeat_recover_in_same_run(self):
        writer = sqlite3.connect(self.history.path)
        self.addCleanup(writer.close)
        state = self.history.monitor_state
        sample = self.history.sample
        stages = []

        def locked_state():
            if not stages:
                writer.execute("BEGIN EXCLUSIVE")
            return state()

        def locked_sample(*args):
            if len(stages) == 1:
                writer.execute("BEGIN IMMEDIATE")
            sample(*args)
            writer.execute("BEGIN IMMEDIATE")

        def wait(delay):
            if writer.in_transaction:
                stages.append(delay)
                writer.rollback()
                return False
            self.stop.set()
            return True

        with patch.object(self.history, "monitor_state", locked_state), \
                patch.object(self.history, "sample", locked_sample), \
                patch.object(self.stop, "wait", wait), self.assertLogs("wastewatcher") as logs:
            monitor(self.history, self.root, self.stop, login=True)
        self.assertEqual(stages, [1, 1, 1])
        for stage in ("state", "sample", "heartbeat"):
            self.assertIn("recovered stage=" + stage, str(logs.output))
        self.assertIsNone(state())
        with self.history.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone(), (1,))

    def until(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("Observer did not reach expected state")
            time.sleep(.025)

    def test_waits_for_target_at_login_then_resumes_after_target_returns_again(self):
        target = self.root / "not-mounted"
        volume = str(self.root.stat().st_dev)

        def waiting():
            state = self.history.monitor_state()
            return state is not None and state[3] == "том недоступен, ожидается подключение"

        with patch("watcher.monitor.LOGIN_DELAY", .2), patch("watcher.monitor.POLL_SECONDS", .15), \
                self.assertLogs("wastewatcher") as logs, ThreadPoolExecutor(max_workers=1) as jobs:
            worker = jobs.submit(monitor, self.history, target, self.stop, login=True)
            try:
                self.until(waiting)
                self.assertFalse(target.exists())
                target.mkdir()
                self.until(lambda: len(self.history.index(target, volume)) == 1)
                target.rmdir()
                self.until(waiting)
                target.mkdir()
                self.until(lambda: len(self.history.index(target, volume)) == 2)
            finally:
                self.stop.set()
            worker.result(timeout=3)
        self.assertIn("recovered stage=volume", str(logs.output))
        self.assertIsNone(self.history.monitor_state())

    @unittest.skipUnless(os.name == "posix", "Renaming a directory with an open lock is a Linux outage fixture")
    def test_running_observer_waits_for_original_storage_and_never_uses_replacement(self):
        volume = str(self.root.stat().st_dev)
        old = self.history.capture(self.root)
        def points():
            return len(self.history.timeline(self.root, volume, 0, float("inf")))

        directory = self.history.directory
        detached = self.base / "offline"
        with patch("watcher.monitor.POLL_SECONDS", .2), self.assertLogs("wastewatcher") as logs, \
                ThreadPoolExecutor(max_workers=1) as jobs:
            worker = jobs.submit(monitor, self.history, self.root, self.stop, login=True)
            try:
                self.until(lambda: points() >= 2)
                directory.rename(detached)
                self.until(lambda: any("retry stage=state" in line for line in logs.output))
                self.assertFalse(directory.exists())
                directory.mkdir()
                self.until(lambda: any("error=StorageOffline" in line for line in logs.output))
                self.assertFalse(list(directory.iterdir()))
                self.assertFalse(worker.done())
                directory.rmdir()
                detached.rename(directory)
                self.until(lambda: any("recovered stage=state" in line for line in logs.output))
                self.until(lambda: points() >= 3)
                self.assertEqual(self.history.index(self.root, volume), [(1, old.finished)])
            finally:
                self.stop.set()
                if detached.exists():
                    if directory.exists():
                        directory.rmdir()
                    detached.rename(directory)
            worker.result(timeout=3)
        self.assertIsNone(self.history.monitor_state())

    def test_missing_database_file_is_not_recreated_inside_owned_directory(self):
        old = self.history.capture(self.root)
        main = self.history.path
        detached = main.rename(main.with_name("detached.sqlite3"))
        with self.assertRaises(FileNotFoundError):
            self.history.monitor_state()
        with self.assertRaises(FileNotFoundError):
            History(self.history.directory)
        self.assertFalse(main.exists())
        detached.rename(main)
        self.assertEqual(self.history.index(self.root, old.volume), [(1, old.finished)])

    def test_full_sample_is_skipped_and_retried_on_later_polls(self):
        real_sample = self.history.sample
        attempts = 0

        def sample(*args):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                exc = sqlite3.OperationalError("database or disk is full")
                exc.sqlite_errorcode = sqlite3.SQLITE_FULL
                raise exc
            real_sample(*args)

        volume = str(self.root.stat().st_dev)
        with patch("watcher.monitor.POLL_SECONDS", .15), self.assertLogs("wastewatcher") as logs, \
                patch.object(self.history, "sample", sample), ThreadPoolExecutor(max_workers=1) as jobs:
            worker = jobs.submit(monitor, self.history, self.root, self.stop, login=True)
            try:
                self.until(lambda: bool(self.history.timeline(self.root, volume, 0, float("inf"))))
            finally:
                self.stop.set()
            worker.result(timeout=3)
        self.assertGreaterEqual(attempts, 3)
        self.assertIn("failure stage=sample error=OperationalError code=13", str(logs.output))
        self.assertIsNone(self.history.monitor_state())

    def test_one_sqlite_io_retry_reopens_connection_but_does_not_hide_persistent_io_failure(self):
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR
        operation = Mock(side_effect=[error, "reopened"])
        with patch.object(self.stop, "wait", return_value=False) as wait, self.assertLogs("wastewatcher"):
            self.assertEqual(retry(self.stop, "state", operation, recover_storage=True, reopen_once=True), "reopened")
            wait.assert_called_once_with(1)
        operation = Mock(side_effect=error)
        with patch.object(self.stop, "wait", return_value=False) as wait, self.assertLogs("wastewatcher"):
            with self.assertRaises(sqlite3.OperationalError):
                retry(self.stop, "state", operation, recover_storage=True, reopen_once=True)
            wait.assert_called_once_with(1)
        self.assertEqual(operation.call_count, 2)

    def test_corruption_still_terminates_without_retrying(self):
        error = sqlite3.DatabaseError("database disk image is malformed")
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        with patch.object(self.history, "sample", side_effect=error) as sample:
            with self.assertRaises(sqlite3.DatabaseError):
                monitor(self.history, self.root, self.stop, login=True)
        sample.assert_called_once()
        self.assertIsNone(self.history.monitor_state())

    def test_sample_reopens_after_one_cantopen_without_a_duplicate(self):
        attempts = []
        real_sample = self.history.sample

        def sample(*args):
            attempts.append(args)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("unable to open database file")
            real_sample(*args)
            self.stop.set()

        with patch.object(self.history, "sample", sample), self.assertLogs("wastewatcher") as logs:
            monitor(self.history, self.root, self.stop, login=True)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertIn("recovered stage=sample", str(logs.output))
        self.assertEqual(self.history.timeline(self.root, attempts[0][1], 0, time.time()), [attempts[0][2:]])

    def test_snapshot_retries_open_once_but_does_not_repeat_an_uncertain_commit(self):
        from watcher.history import scan
        connect = self.history.connection
        for committed in (False, True):
            attempts = []

            @contextmanager
            def failing():
                attempts.append(1)
                if len(attempts) == 1 and not committed:
                    raise sqlite3.OperationalError("unable to open database file")
                with connect() as db:
                    yield db
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("disk I/O error")

            with (patch.object(self.history, "connection", failing),
                  patch("watcher.history.scan", wraps=scan) as scans,
                  patch.object(self.stop, "wait", return_value=False), self.assertLogs("wastewatcher")):
                if committed:
                    with self.assertRaises(UnconfirmedWrite):
                        background_capture(self.history, self.root, self.stop)
                else:
                    background_capture(self.history, self.root, self.stop)
            self.assertEqual(len(attempts), 1 if committed else 2)
            self.assertEqual(scans.call_count, 1)
            with connect() as db:
                for table in ("snaps", "samples"):
                    self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1 + committed)

    @unittest.skipUnless(os.name == "nt", "Windows session event")
    def test_stop_is_scoped_and_released_even_without_storage(self):
        missing = self.base / "missing"
        with monitor_stop(missing) as stop:
            self.assertTrue(monitor_running(missing))
            self.assertFalse(signal_monitor(self.history.directory))
            with self.assertRaises(FileExistsError), monitor_stop(missing):
                self.fail("duplicate monitor")
            self.assertFalse(stop.is_set())
            self.assertTrue(signal_monitor(missing))
            self.assertTrue(stop.wait(0))
        self.assertFalse(monitor_running(missing))
        self.assertFalse(missing.exists())
