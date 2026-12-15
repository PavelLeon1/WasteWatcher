import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from watcher import storage
from watcher.history import History, PROJECT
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
