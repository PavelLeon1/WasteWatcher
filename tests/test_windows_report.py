import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from watcher import windows_report as report
from watcher.history import History, PROJECT
from watcher.scanning import Snapshot
from watcher.views import volume_breakdown, volume_details


SAMPLE = """0x1234
95 60
Total: 10 (1 000 bytes)
Free: 2 (200 bytes)
Reserved: 0 (10 bytes)
Allocated: 8 (800 bytes)
Cluster size: 100
System files: count: 10 allocated: 50 bytes (50 B)
    0x123: 30 bytes (30 B) $MFT
System Volume Information: allocated: 100 bytes (100 B)
Directories: count: 5 allocated: 20 bytes (20 B)
Files: count: 4 allocated: 630 bytes (630 B)
    Default: 4
        Allocated: 2
        Bytes: 600 (600 B)
    Named: 1
        Allocated: 1
        Bytes: 20 (20 B)
    Metadata: 1
        Allocated: 1
        Bytes: 10 (10 B)
"""


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(PROJECT.anchor)
        now = time.time()
        self.snap = Snapshot(str(self.root), "4660", now-5, now, 190, capacity=1000,
                             folders={".": [500, 500, 1]}, extra_allocations={"Резерв тома": 10},
                             holes={"System Volume Information": {"tree:нет доступа": 1}})
        directory = patch.object(report.io, "checked_directory",
                                 return_value=(self.root, SimpleNamespace(st_dev=4660)))
        self.addCleanup(directory.stop)
        directory.start()

    def test_svi_includes_shadow_allocations_and_streams_exclude_default(self):
        with patch.object(report, "request", return_value=SAMPLE) as request:
            self.assertEqual(report.diagnose(self.snap, lambda: False), "")
            self.assertTrue(report.diagnose(self.snap, lambda: False))
            request.assert_called_once()
        self.assertEqual(self.snap.diagnostic["streams"], 30)
        self.assertEqual(sum(self.snap.extra_allocations.values()), 210)
        self.assertEqual(volume_breakdown(self.snap, 500)[0], 100)
        self.assertIn("использовано 60 Б", volume_details(self.snap, 500, 100, None))

    def test_no_shadow_split_if_unavailable_or_inconsistent(self):
        for value in ("unknown", "105 60", "95 96"):
            result = report.parse_report(SAMPLE.replace("95 60", value), self.snap)
            self.assertNotIn("shadow", result)
            self.assertEqual(sum(report.categories(result).values()), 200)

    def test_reject_other_volumes_layouts_totals_and_clock_drift(self):
        for bad in ("", SAMPLE[:90], SAMPLE.replace("1234", "4321"), SAMPLE.replace("1 000", "1024"),
                    SAMPLE.replace("630", "629"), SAMPLE.replace("600", "601"),
                    SAMPLE.replace("200 bytes", "200000000 bytes")):
            with self.subTest(bad=bad[:8]), self.assertRaises((ValueError, IndexError)):
                report.parse_report(bad, self.snap)
        with patch.object(report, "request", return_value=SAMPLE):
            self.snap.finished -= 121
            self.assertTrue(report.diagnose(self.snap, lambda: False))
            self.assertFalse(self.snap.diagnostic)

    def test_decline_timeout_and_invalid_response_preserve_standard_measurements(self):
        for exc in (report.Declined(), TimeoutError(), OSError(), ValueError()):
            with patch.object(report, "request", side_effect=exc) as request:
                self.assertTrue(report.diagnose(self.snap, lambda: False))
                request.assert_called_once()
            self.assertEqual(volume_breakdown(self.snap, 500)[0], 300)
            self.assertFalse(self.snap.diagnostic)

    def test_no_prompt_if_svi_already_covered_and_no_overflow(self):
        with patch.object(report, "request", return_value=SAMPLE) as request:
            self.snap.folders["."][1] = 780
            self.assertTrue(report.diagnose(self.snap, lambda: False))
            self.assertFalse(self.snap.diagnostic)
            request.reset_mock()
            self.snap.folders["System Volume Information"] = [5, 5, 1]
            self.assertTrue(report.diagnose(self.snap, lambda: False))
            self.snap.holes = {}
            self.assertTrue(report.diagnose(self.snap, lambda: False))
            request.assert_not_called()

    def test_untrusted_parameters_are_rejected_before_launch(self):
        for letter, name in (("AA", "WasteWatcher-" + "0"*32), ("C", "arbitrary")):
            with self.assertRaises(ValueError):
                report._launch(letter, name)

    def test_capture_is_opt_in_and_later_snapshots_only_show_reference(self):
        (PROJECT / "tmp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=PROJECT / "tmp") as tmp:
            db = History(Path(tmp) / "data")
            with (patch("watcher.history.scan", return_value=self.snap),
                  patch.object(report, "request", return_value=SAMPLE) as request):
                db.capture(self.root)
                request.assert_not_called()
                db.capture(self.root, diagnostic=report.diagnose)
                request.assert_called_once()
            first, second = db.load(1), db.load(2)
            self.assertIsNone(db.volume_reference(second))
            self.assertEqual(db.volume_reference(first)["shadow"], 95)
            self.assertEqual(volume_breakdown(first, 500)[0], 300)
            self.assertEqual(volume_breakdown(second, 500)[0], 100)
