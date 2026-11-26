import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from watcher.history import PROJECT
from watcher.monitor import start_background


@unittest.skipUnless(os.name == "nt", "Windows background launcher")
class BackgroundProcessTest(unittest.TestCase):
    def test_pythonw_starts_and_cli_stops_same_observer(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as folder:
            demo = Path(folder)
            shutil.copy2(PROJECT / "analyzer.py", demo)
            shutil.copytree(PROJECT / "watcher", demo / "watcher", ignore=shutil.ignore_patterns("__pycache__"))
            target = demo / "test disk"
            target.mkdir()
            (target / "sample.bin").write_bytes(b"t" * 8192)
            with patch("watcher.monitor.PROJECT", demo):
                process = start_background(target)
            try:
                dbfile = demo / ".wastewatcher" / "history.sqlite3"
                limit = time.monotonic() + 12
                captures = 0
                while not captures and time.monotonic() < limit:
                    self.assertIsNone(process.poll(), "pythonw exited during startup")
                    if dbfile.exists():
                        con = sqlite3.connect(dbfile.as_uri() + "?mode=ro", uri=True)
                        try:
                            if con.execute("SELECT 1 FROM sqlite_master WHERE name='snaps'").fetchone():
                                captures = con.execute("SELECT COUNT(*) FROM snaps").fetchone()[0]
                        finally:
                            con.close()
                    time.sleep(.05)
                self.assertEqual(captures, 1)
                result = subprocess.run([sys.executable, str(demo / "analyzer.py"), "--stop"],
                                        cwd=demo, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(process.wait(timeout=10), 0)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
