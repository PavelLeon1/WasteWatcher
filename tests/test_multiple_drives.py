from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from watcher import history, monitor, observer_controls as controls, winui_bridge
from watcher.scanning import MIB, Snapshot


@unittest.skipUnless(os.name == "nt", "Windows drive letters")
class MultipleDriveTests(unittest.TestCase):
    def setUp(self):
        from watcher.platform_io import drive_type
        roots = [Path(f"{letter}:\\") for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                 if drive_type(f"{letter}:\\") == 3 and Path(f"{letter}:\\").is_dir()]
        if len(roots) < 2:
            self.skipTest("Two fixed local volumes required")
        self.primary, self.other = roots[:2]
        tmp = tempfile.TemporaryDirectory(dir=history.PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "data"
        self.store = history.History(self.directory)
        controls.configure(self.directory, "area", str(self.primary))
        self.command("addDrive", str(self.other))

    def command(self, action, value):
        return controls.request(self.directory, dict(action=action, target=str(self.primary), value=value), True)

    def test_scoped_history_and_independent_drops(self):
        now = time.time()
        for root, free in ((self.primary, 900), (self.other, 250)):
            volume = str(root.stat().st_dev)
            self.store.sample(root, volume, now - 60, 1000 * MIB)
            self.store.save(Snapshot(str(root), volume, now - 10, now, free=free * MIB))
        with self.store.connection() as db:
            db.execute("INSERT INTO monitor VALUES(1,?,?,0)", (str(self.primary), now))
            db.execute("INSERT INTO watch_session VALUES(1,?,0,1,?)", (now, now))
        before = self.store.path.read_bytes()
        state = controls.overview(self.directory, True)
        self.assertEqual([d["loss"] for d in state["drives"]], [None, 750 * MIB])
        primary = winui_bridge.dashboard(self.directory)
        other = winui_bridge.dashboard(self.directory, drive=str(self.other))
        self.assertEqual(primary["area"], self.primary.drive)
        self.assertEqual(other["area"], self.other.drive)
        self.assertEqual(other["free"], 250 * MIB)
        self.assertIsNone(other["comparison"])
        with self.assertRaises(winui_bridge.ExpiredSelection):
            winui_bridge.dashboard(self.directory, primary["choices"][0]["key"], drive=str(self.other))
        self.assertEqual(before, self.store.path.read_bytes())
        self.command("removeDrive", str(self.other))
        with self.assertRaises(winui_bridge.ExpiredSelection):
            winui_bridge.dashboard(self.directory, drive=str(self.other))
        self.command("addDrive", str(self.other))
        self.assertEqual(other, winui_bridge.dashboard(self.directory, drive=str(self.other)))

    def test_reject_duplicate_and_untrusted_targets(self):
        for value in (str(self.primary), str(self.other), ".", r"\\server\share", "Q:/tmp", "x", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.command("addDrive", value)
        with self.assertRaises(history.Busy):
            self.command("area", str(self.other))
        with self.assertRaises(ValueError):
            self.command("capture", str(self.primary))
        self.assertEqual(len(controls.overview(self.directory, True)["drives"]), 2)

    def test_polls_during_scan_and_one_worker(self):
        stop, release, finished = threading.Event(), threading.Event(), threading.Event()
        active = []
        order = []

        def capture(store, root, shutdown, volume, cache, speed):
            active.append(root)
            order.append((root, len(active)))
            try:
                if root == self.primary:
                    release.wait(5)
                else:
                    finished.set()
                return SimpleNamespace(free=1000 * MIB)
            finally:
                active.remove(root)

        with patch.object(monitor, "POLL_SECONDS", .12), patch.object(monitor, "background_capture", capture), \
                ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(monitor.monitor, self.store, self.primary, stop)
            try:
                for _ in range(60):
                    with self.store.connection() as db:
                        samples = db.execute("SELECT COUNT(*) FROM samples GROUP BY target").fetchall()
                    if len(samples) == 2 and min(samples)[0] >= 2:
                        break
                    time.sleep(.04)
                self.assertEqual(len(samples), 2)
                self.assertGreaterEqual(min(samples)[0], 2)
                self.assertEqual(order, [(self.primary, 1)])
                release.set()
                self.assertTrue(finished.wait(4))
                self.assertEqual(order, [(self.primary, 1), (self.other, 1)])
            finally:
                release.set()
                stop.set()
                worker.result(timeout=6)

    def test_replacement_volume_never_scanned(self):
        with self.store.connection() as db:
            db.execute("UPDATE watch_drives SET volume='0'")
        self.assertFalse(controls.overview(self.directory, True)["drives"][1]["available"])
        stop = threading.Event()
        with patch.object(monitor, "POLL_SECONDS", .12), patch.object(monitor, "background_capture") as capture, \
                ThreadPoolExecutor(max_workers=1) as pool:
            capture.return_value = SimpleNamespace(free=1000 * MIB)
            worker = pool.submit(monitor.monitor, self.store, self.primary, stop)
            try:
                for _ in range(40):
                    if capture.called:
                        break
                    time.sleep(.05)
                self.assertTrue(capture.called)
                self.assertTrue(all(call.args[1] == self.primary for call in capture.call_args_list))
                with self.store.connection() as db:
                    self.assertEqual(db.execute("SELECT DISTINCT target FROM samples").fetchall(),
                                     [(os.path.normcase(str(self.primary)),)])
            finally:
                stop.set()
                worker.result(timeout=6)
