import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from watcher import history, monitor, observer_controls as controls, winui_bridge
from watcher.platform_io import monitor_running, signal_monitor
from watcher.scanning import MIB, Snapshot


class ObserverControlsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=history.PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "history"
        self.store = history.History(self.directory)
        self.root = Path(tmp.name) / "Папка с пробелами"
        self.root.mkdir()
        self.source = self.root / "sample"
        self.source.write_bytes(b"test" * 2048)
        self.volume = str(self.root.stat().st_dev)

    def send(self, action, value=None):
        target = controls.overview(self.directory, True)["target"]
        return controls.request(self.directory, dict(action=action, value=value, target=target), True)

    def test_isolated_read_only_and_foreign_commands(self):
        before = self.store.path.read_bytes()
        with patch.object(monitor, "startup_value", side_effect=AssertionError):
            info = self.send("status")
            self.assertEqual(info["startup"], "isolated")
            self.assertEqual(info["recent"], [])
            for action in ("startup", "bogus", "stop"):
                with self.assertRaises(ValueError):
                    self.send(action, True)
            with self.assertRaises(ValueError):
                controls.request(self.directory, dict(action="start", target="changed"), True)
        self.assertEqual(before, self.store.path.read_bytes())

    def test_options_and_scope_selection(self):
        self.assertEqual(self.send("status")["speed"], "auto")
        for speed in ("quiet", "adaptive", "auto"):
            self.assertEqual(self.send("speed", speed)["speed"], speed)
            self.assertEqual(self.send("status")["speed"], speed)
        with self.assertRaises(ValueError):
            self.send("speed", "invalid")
        with self.assertRaises(ValueError):
            self.send("area", str(self.directory))
        for key, value in (("area", "."), ("area", str(self.source)), ("interval", 2),
                           ("profile", "unknown"), ("alerts", 1)):
            with self.assertRaises(ValueError):
                self.send(key, value)
        self.assertEqual(self.send("area", str(self.root))["target"], str(self.root))
        self.assertIsNone(winui_bridge.dashboard(self.directory))
        self.assertEqual(self.send("interval", 1800)["interval"], 1800)
        self.assertFalse(self.send("alerts", False)["alerts"])
        self.assertEqual(self.send("profile", "detailed")["days"], 60)
        now = time.time()
        old = now - 40 * 86400
        self.store.save(Snapshot(str(self.root), self.volume, old - 1, old, free=1024))
        self.store.sample(self.root, self.volume, now, 1024)
        self.assertEqual(self.send("status")["count"], 1)
        self.assertEqual(self.send("profile", "compact")["budget"], 192 * MIB)
        self.assertEqual(self.send("status")["count"], 1)
        self.store.sample(self.root, self.volume, now + 60, 1024)
        self.assertEqual(self.send("status")["count"], 0)

    def test_manual_capture_uses_selected_directory(self):
        self.send("area", str(self.root))
        with subprocess.Popen([sys.executable, "-X", "utf8", "-m", "watcher.winui_bridge",
                               "--directory", str(self.directory), "--observer"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            process.stdin.write(json.dumps(dict(action="capture", target=str(self.root))).encode() + b"\n")
            process.stdin.flush()
            self.assertEqual(process.wait(timeout=20), 0, process.stderr.read())
            result = json.loads(process.stdout.read())["observer"]
        self.assertEqual(result["count"], 1)
        self.assertEqual(winui_bridge.dashboard(self.directory)["area"], self.root.name)
        self.assertEqual(self.source.read_bytes(), b"test" * 2048)

    def test_active_registration_and_alert(self):
        now = time.time()
        with self.store.connection() as db:
            db.execute("INSERT INTO monitor VALUES(1,?,?,0)", (str(self.root), now))
        self.store.sample(self.root, self.volume, now - 70, 910 * MIB)
        self.store.sample(self.root, self.volume, now - 10, 300 * MIB)
        info = self.send("status")
        self.assertTrue(info["legacy"])
        self.assertEqual(info["loss"], 610 * MIB)
        with self.assertRaises(history.Busy):
            self.send("pause")
        self.assertIsNone(self.send("alerts", False)["loss"])
        with patch.object(monitor, "startup_value", return_value="unknown.exe --watch"):
            self.assertEqual(controls.registration(self.root, self.directory, False)[0], "other")

    @unittest.skipUnless(os.name == "nt", "Windows registry")
    def test_scoped_login_command_and_protected_other_installation(self):
        self.send("area", str(self.root))
        registry = MagicMock()
        command = dict(action="startup", value=True, target=str(self.root))
        with patch.dict("sys.modules", winreg=registry), patch.object(monitor, "startup_value", return_value=""):
            controls.request(self.directory, command)
            saved = registry.SetValueEx.call_args.args[-1]
            self.assertIn("--existing-history", saved)
            self.assertIn("--after-login", saved)
            self.assertIn(str(self.directory), saved)
        command["value"] = False
        with patch.dict("sys.modules", winreg=registry), patch.object(monitor, "startup_value", return_value="another"):
            with self.assertRaises(ValueError):
                controls.request(self.directory, command)
            registry.DeleteValue.assert_not_called()
        with patch.dict("sys.modules", winreg=registry), patch.object(monitor, "startup_value", return_value=saved):
            controls.request(self.directory, command)
            registry.DeleteValue.assert_called_once()

    def test_cancel_before_scan_does_not_save_snapshot(self):
        self.send("area", str(self.root))
        request = json.dumps(dict(action="capture", target=str(self.root))).encode() + b"\n"
        result = subprocess.run([sys.executable, "-X", "utf8", "-m", "watcher.winui_bridge",
                                 "--directory", str(self.directory), "--observer"],
                                input=request, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 4)
        self.assertEqual(self.send("status")["count"], 0)

    @unittest.skipUnless(os.name == "nt", "Windows observer")
    def test_windows_observer_start_pause_resume_stop(self):
        self.send("area", str(self.root))
        self.send("interval", 7200)
        children = []
        start = monitor.start_background

        def launch(*args):
            children.append(start(*args))
            return children[-1]

        try:
            with patch.object(monitor, "start_background", launch):
                self.send("start")
            for _ in range(100):
                info = self.send("status")
                if info["recent"] and info["fresh"]:
                    break
                time.sleep(.1)
            self.assertTrue(info["recent"])
            self.assertFalse(info["legacy"])
            self.assertTrue(self.send("pause")["paused"])
            time.sleep(3.3)
            self.assertTrue(self.send("status")["paused"])
            self.assertFalse(self.send("resume")["paused"])
            self.send("stop")
            self.assertEqual(children[0].wait(timeout=12), 0)
            self.assertFalse(self.send("status")["running"])
        finally:
            if monitor_running(self.directory):
                signal_monitor(self.directory)
            for child in children:
                child.wait(timeout=12)
