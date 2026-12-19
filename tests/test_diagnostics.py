import logging
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from watcher.history import History, LOG, PROJECT, setup_log
from watcher.monitor import monitor
from watcher.recovery import log_failure
from watcher.scanning import scan


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "private-directory"
        self.root.mkdir()
        self.history = History(base / "state")
        for attr, value in (("handlers", []), ("propagate", False)):
            isolated = patch.object(LOG, attr, value)
            isolated.start()
            self.addCleanup(isolated.stop)
        self.addCleanup(LOG.setLevel, LOG.level)
        self.addCleanup(self.close_log)

    def close_log(self):
        for handler in LOG.handlers[:]:
            LOG.removeHandler(handler)
            handler.close()

    def read(self, role):
        return (self.history.directory / (role + ".log")).read_text(encoding="utf-8")

    def test_volume_exception_paths_only_in_verbose_log(self):
        for verbose in (False, True):
            role = "verbose" if verbose else "monitor"
            setup_log(self.history.directory, role, verbose)
            stop = threading.Event()

            def unavailable(root):
                stop.set()
                raise FileNotFoundError(2, "missing", str(root))

            with patch("watcher.monitor.space", unavailable):
                monitor(self.history, self.root, stop)
            log = self.read(role)
            self.assertIn("failure stage=volume error=FileNotFoundError code=2", log)
            self.assertEqual(self.root.name in log, verbose)
            self.assertEqual("Traceback" in log, verbose)

    def test_exception_chain_and_skip_paths_do_not_reach_normal_file(self):
        setup_log(self.history.directory, "desktop")
        # A debug setting outside setup_log must not broaden the file's level.
        LOG.setLevel(logging.DEBUG)
        for stage in ("background_scan", "manual_scan", "refresh"):
            try:
                try:
                    raise PermissionError(13, "denied", str(self.root))
                except PermissionError as cause:
                    raise ValueError(f"unavailable {self.root}") from cause
            except ValueError as exc:
                log_failure(stage, exc)
        scan(self.root.parent, self.root)
        log = self.read("desktop")
        self.assertEqual(log.count("error=ValueError"), 3)
        for secret in (self.root.name, "Traceback", "PermissionError", "skip "):
            self.assertNotIn(secret, log)

    def test_scan_rechecks_every_ancestor_but_reads_each_leaf_once(self):
        (self.root / "folder" / "child").mkdir(parents=True)
        original = Path.lstat
        checks = []

        def track(path):
            checks.append(path)
            return original(path)

        with patch.object(Path, "lstat", track):
            result = scan(self.root, self.history.directory)
        self.assertFalse(result.holes)
        self.assertEqual(checks.count(self.root / "folder" / "child"), 1)
        self.assertEqual(checks.count(self.root / "folder"), 2)
        # Initial scope, each of the three visits and the final volume check.
        self.assertEqual(checks.count(self.root), 5)

    def test_reused_parent_path_does_not_reuse_its_attributes(self):
        parent = self.root / "folder"
        child = parent / "child"
        child.mkdir(parents=True)
        original = Path.lstat
        reads = 0

        def recheck(path):
            nonlocal reads
            if path == parent:
                reads += 1
                if reads == 2:
                    return SimpleNamespace(st_mode=stat.S_IFLNK)
            self.assertNotEqual(path, child)
            return original(path)

        with patch.object(Path, "lstat", recheck):
            result = scan(self.root, self.history.directory)
        self.assertEqual(reads, 2)
        self.assertEqual(result.holes, {"folder/child": {"tree:символическая ссылка": 1}})

    def test_measurement_times_are_logged_without_paths(self):
        setup_log(self.history.directory, "monitor")
        (self.root / "sample").touch()
        self.history.capture(self.root)
        log = self.read("monitor")
        for field in ("validation_s=", "listing_s=", "file_measure_s=", "attempts=1 ",
                      "throttle_s=", "pack_s=", "store_s="):
            self.assertIn(field, log)
        self.assertNotIn(self.root.name, log)
