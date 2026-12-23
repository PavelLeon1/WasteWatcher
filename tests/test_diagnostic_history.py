from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from watcher import diagnostic_history as diagnostics, winui_bridge
from watcher.history import History, PROJECT
from watcher.scanning import MIB, Snapshot


@unittest.skipUnless(os.name == "nt", "Windows volume history")
class DiagnosticHistoryTests(unittest.TestCase):
    def setUp(self):
        (PROJECT / "tmp").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "history"
        self.path = self.directory / diagnostics.FILE
        self.db = History(self.directory)
        root = Path(PROJECT.anchor)
        self.drive = root.drive[0].upper()
        self.volume = str(root.stat().st_dev)
        now = time.time()
        self.db.save(Snapshot(str(root), self.volume, now - 60, now, free=200 * MIB))
        self.report = dict(version=1, drive=self.drive, elapsedSeconds=30, cancelled=True,
                           startedUtc=datetime.fromtimestamp(now - 30, timezone.utc).isoformat(),
                           to=15, biggestDrop=600 * MIB, recovered=590 * MIB,
                           candidates=[dict(process=dict(pid=21, image="Writer", started=123),
                                            growth=576 * MIB),
                                       dict(process=dict(pid=0, image="unknown", started=0), growth=20)],
                           writers=[dict(path="sensitive")], lost=0, skipped=1, missed=2)
        self.report["from"] = 1

    def save(self):
        return diagnostics.save(self.directory, self.report, self.volume)

    def test_partial_report_keeps_only_summary_and_matches_the_volume(self):
        initial = self.db.path.read_bytes()
        rows = self.save()
        self.assertEqual(rows[0]["candidates"], [{"name": "Writer", "growth": 576 * MIB}])
        self.assertEqual(rows, winui_bridge.dashboard(self.directory)["reports"])
        self.assertEqual(initial, self.db.path.read_bytes())
        self.assertEqual([], diagnostics.read(self.directory, self.drive, "other"))
        self.assertEqual([], diagnostics.read(self.directory, "!", self.volume))
        text = self.path.read_text(encoding="utf-8")
        for value in ("pid", "started", "sensitive", "unknown", "writers"):
            self.assertNotIn(value, text)

    def test_limit_and_failed_replace(self):
        for i in range(diagnostics.LIMIT + 2):
            self.report["missed"] = i
            rows = self.save()
        self.assertEqual(len(rows), diagnostics.LIMIT)
        self.assertEqual(rows[-1]["missed"], 2)
        initial = self.path.read_bytes()
        before = set(self.directory.iterdir())
        with patch.object(diagnostics.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            self.save()
        self.assertEqual(initial, self.path.read_bytes())
        self.assertEqual(before, set(self.directory.iterdir()))

    def test_invalid_times_names_sizes_and_volume(self):
        with self.assertRaises(ValueError):
            diagnostics.save(self.directory, self.report, self.volume + "0")
        for changes in ({"version": 2}, {"from": 16}, {"to": 31}, {"lost": -1},
                        {"elapsedSeconds": float("nan")}, {"drive": "Z:\\"}, {"recovered": 800 * MIB}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                diagnostics.save(self.directory, self.report | changes, self.volume)
        for name in ("unsafe/path", "C:\\a", "sample\n", "a\u202eb", "x" * 129):
            self.report["candidates"][0]["process"]["image"] = name
            with self.assertRaises(ValueError):
                self.save()
        self.assertFalse(self.path.exists())

    def test_foreign_storage_and_links_rejected(self):
        self.path.write_bytes(b"untouched")
        os.link(self.path, self.directory.parent / "other")
        with self.assertRaises(ValueError):
            self.save()
        self.assertEqual(self.path.read_bytes(), b"untouched")
        self.path.unlink()
        with self.db.connection() as conn:
            conn.execute("PRAGMA application_id=123")
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.path.exists())

    def test_corruption_does_not_hide_snapshots_or_get_overwritten(self):
        for content in (b"{", json.dumps({"version": 2, "items": []}).encode(),
                        b" " * (diagnostics.MAX_BYTES + 1)):
            self.path.write_bytes(content)
            data = winui_bridge.dashboard(self.directory)
            self.assertIsNone(data["reports"])
            self.assertEqual(data["free"], 200 * MIB)
            with self.assertRaises(ValueError):
                self.save()
            self.assertEqual(content, self.path.read_bytes())
