"""History storage display and asynchronous refresh, without a desktop session."""
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from watcher.desktop import Window
from watcher.history import History, HistoryUsage, PROJECT
from watcher.scanning import MIB, Snapshot
from watcher.views import LAST_TWO, history_usage_summary, stamp


class UsageTextTest(unittest.TestCase):
    def test_usage_is_global_and_span_is_only_for_selected_area(self):
        now = time.time()
        start = now - (3 * 86400 + 4 * 3600 + 5 * 60)
        total, area, percent = history_usage_summary(HistoryUsage(217*MIB, 384*MIB, 72, 10, start, now))
        self.assertIn("217 МиБ из 384 МиБ (57 %)", total)
        self.assertIn("всего: 72", total)
        self.assertAlmostEqual(percent, 217 / 384 * 100)
        self.assertIn("в области: 10", area)
        self.assertIn("3 дн. 4 ч 5 мин", area)
        self.assertIn(stamp(start), area)
        self.assertIn(stamp(now), area)

    def test_empty_single_and_brief_history_do_not_promise_full_coverage(self):
        now = time.time()
        total, area, percent = history_usage_summary(HistoryUsage(0, 384*MIB, 0, 0, None, None))
        self.assertIn("0 Б из 384 МиБ (0 %)", total)
        self.assertIn("нет снимков", area)
        self.assertEqual(percent, 0)
        total, area, percent = history_usage_summary(HistoryUsage(512, 384*MIB, 1, 1, now, now))
        self.assertIn("<1 %", total)
        self.assertGreater(percent, 0)
        self.assertIn("один снимок", area)
        self.assertIn(stamp(now), area)
        self.assertNotIn("Доступная история", area)
        total, area, percent = history_usage_summary(HistoryUsage(384*MIB, 384*MIB, 3, 2, now-20, now))
        self.assertIn("<1 мин", area)
        self.assertEqual(percent, 100)


class UsageRefreshTest(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        ui = self.ui = Window.__new__(Window)
        ui.root = base / "drive"
        ui.root.mkdir()
        ui.db = History(base / "state")
        ui.starting_monitor = ui.startup_directory = None
        ui.registration = Mock(return_value="off")
        ui.jobs = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(ui.jobs.shutdown, wait=True)
        # Keep the selected period empty with both chart and snapshot caches warm.
        ui.period_settings = LAST_TWO, "", ""
        ui.cache_key = ui.chart_key = ()
        ui.revision = ui.usage_at = 0
        ui.usage_label, ui.usage_bar, ui.usage_area = Mock(), Mock(), Mock()
        ui.watch_button, ui.arrange_controls, ui.indicator, ui.login = Mock(), Mock(), Mock(), Mock()
        ui.login.get.return_value = False

    def refresh(self):
        self.ui.request()
        with patch("watcher.desktop.monitor_running", return_value=False):
            self.ui.accept(self.ui.fetch_job.result(timeout=10))

    def test_refresh_not_blocked_by_unchanged_period_or_other_disk(self):
        ui = self.ui
        self.refresh()
        self.assertIn("всего: 0", ui.usage_label.configure.call_args.kwargs["text"])
        now = time.time()
        ui.db.save(Snapshot(str(ui.root), "other-disk", now-1, now, 500))
        with patch.object(ui.db, "usage", wraps=ui.db.usage) as read:
            self.refresh()
            read.assert_not_called()
            ui.usage_at = 0
            self.refresh()
            read.assert_called_once_with(ui.root, str(ui.root.stat().st_dev))
        self.assertIn("всего: 1", ui.usage_label.configure.call_args.kwargs["text"])
        self.assertIn("нет снимков", ui.usage_area.configure.call_args.kwargs["text"])
        self.assertGreater(ui.usage_bar.configure.call_args.kwargs["value"], 0)

    def test_open_desktop_expires_old_history_without_new_scans(self):
        ui = self.ui
        volume = str(ui.root.stat().st_dev)
        old = time.time() - 31 * 86400
        ui.db.save(Snapshot(str(ui.root), volume, old-1, old, 500))
        ui.db = History(ui.db.directory)
        self.refresh()
        self.assertIn("всего: 0", ui.usage_label.configure.call_args.kwargs["text"])
        self.assertEqual(ui.db.index(ui.root, volume), [])
        self.assertEqual(ui.db.timeline(ui.root, volume, 0, time.time()), [])

    def test_stale_payload_is_ignored_and_failure_clears_display(self):
        ui = self.ui
        ui.request()
        ui.revision += 1
        ui.accept(ui.fetch_job.result(timeout=10))
        ui.usage_label.configure.assert_not_called()
        with patch.object(ui.db, "usage", side_effect=sqlite3.OperationalError("locked")), self.assertLogs("wastewatcher"):
            self.refresh()
        self.assertIn("недоступна", ui.usage_label.configure.call_args.kwargs["text"])
        ui.usage_area.configure.assert_called_once_with(text="")
        ui.usage_bar.configure.assert_called_once_with(value=0)
