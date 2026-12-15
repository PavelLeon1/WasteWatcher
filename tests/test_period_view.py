"""Calendar, folder-comparison and observer display regressions without Tk."""
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from watcher.desktop import Window
from watcher.history import History, PROJECT
from watcher.platform_io import INDIRECT_REASONS
from watcher.scanning import Snapshot
from watcher.views import (LAST_HOUR, YESTERDAY, bounds, comparison_index, comparison_note,
                           observation_status, skip_group, stamp)


class CalendarTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(time, "tzset"), "local time zone can only be overridden in this test on POSIX")
    def test_hour_and_yesterday_at_both_dst_changes(self):
        timezone = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "EST5EDT,M3.2.0,M11.1.0"
            time.tzset()
            parse = lambda value: datetime.fromisoformat(value).timestamp()
            # March skips 02:00; in November the second 01:30 follows the first.
            for now, expected_start in [("2026-03-08T03:30:00-04:00", "2026-03-08T01:30:00-05:00"),
                                        ("2026-11-01T01:30:00-05:00", "2026-11-01T01:30:00-04:00")]:
                with self.subTest(now=now):
                    self.assertEqual(bounds(LAST_HOUR, at=parse(now)), (parse(expected_start), parse(now)))
            for day, expected_hours in [("2026-03-09", 23), ("2026-11-02", 25)]:
                today = datetime.fromisoformat(day).timestamp()
                first, end = bounds(YESTERDAY, at=today + 12 * 3600)
                self.assertLess(end, today)
                self.assertAlmostEqual(end - first, expected_hours * 3600, places=5)
                self.assertEqual(datetime.fromtimestamp(first).hour, 0)
        finally:
            if timezone is None:
                os.environ.pop("TZ")
            else:
                os.environ["TZ"] = timezone
            time.tzset()


class HourComparisonTest(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "drive"
        self.root.mkdir()
        self.volume = str(self.root.stat().st_dev)
        self.db = History(base / "history")
        self.now = float(int(time.time()))
        self.first, self.end = bounds(LAST_HOUR, at=self.now)

    def save(self, age, growth=0, root=None, volume=None):
        at = self.now - age
        self.db.save(Snapshot(str(root or self.root), volume or self.volume, at-1, at, 500-growth,
                              folders={".": [growth, growth, 1]}))
        return at

    def result(self):
        rows, fallback = comparison_index(self.db, self.root, self.volume, LAST_HOUR, self.first, self.end)
        return [r[1] for r in rows], fallback

    def test_nearest_preceding_same_area_and_volume_and_only_with_one_current(self):
        self.save(4800)
        previous = self.save(4050)
        self.save(3700, volume="different_volume")
        self.save(3650, root=self.root / "different_folder")
        self.assertEqual(self.result(), ([], False))
        current = self.save(30)
        self.assertEqual(self.result(), ([previous, current], True))
        self.assertIn("1 ч 7 мин", comparison_note(previous, current, True))
        self.assertIn("не итог за час", comparison_note(previous, current, True))
        later = self.save(10)
        self.assertEqual(self.result(), ([current, later], False))

    def test_no_fallback_across_outage_and_exact_boundary_is_in_period(self):
        self.save(7300)
        recent = self.save(10)
        self.assertEqual(self.result(), ([recent], False))
        boundary = self.save(3600)
        self.assertEqual(self.result(), ([boundary, recent], False))

    def window(self):
        ui = Window.__new__(Window)
        ui.root, ui.db, ui.startup_directory = self.root, self.db, None
        ui.registration = Mock(return_value="off")
        ui.jobs = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(ui.jobs.shutdown, wait=True)
        ui.period_settings = LAST_HOUR, "", ""
        ui.cache_key = ui.chart_key = None
        ui.revision = ui.usage_at = 0
        return ui

    def test_window_keeps_chart_strict_when_fallback_activates_with_same_endpoints(self):
        previous = self.save(3595, 10)
        current = self.save(30, 50)
        self.db.sample(self.root, self.volume, self.now-120, 470)
        ui = self.window()

        with patch("watcher.desktop.time.time", return_value=self.now):
            ui.request()
            _, ui.cache_key, ui.chart_key, chart, update, _, _, _ = ui.fetch_job.result(timeout=10)
        self.assertFalse(update[1][3])
        self.assertEqual(chart[0][0][0], previous)

        with patch("watcher.desktop.time.time", return_value=self.now+10):
            ui.request()
            _, new_key, _, chart, update, _, _, observer = ui.fetch_job.result(timeout=10)
        self.assertNotEqual(new_key, ui.cache_key)
        self.assertTrue(update[1][3])
        self.assertEqual(update[5]["."], (10, 50))
        self.assertEqual(chart[0], [(self.now-120, 470), (current, 450)])
        self.assertEqual(observer[1:3], (current, current))

    def test_window_will_not_load_another_area_on_a_prune_race(self):
        self.save(4050, 10)
        current = self.save(30, 50)
        ui = self.window()
        foreign = Snapshot(str(self.root), "foreign-volume", current-1, current, 500)
        with patch.object(self.db, "load", return_value=foreign), self.assertLogs("wastewatcher"):
            ui.request()
            _, key, _, _, update, _, _, observation = ui.fetch_job.result(timeout=10)
        self.assertIsNone(key)
        self.assertEqual(update[:2], (None, None))
        self.assertIn("Не удалось прочитать историю", observation[-1])


class ObserverStatusTest(unittest.TestCase):
    def status(self, **kwargs):
        state = dict(windows=True, running=False, state=None, selected=True, registration="off", at=1000)
        return observation_status(**(state | kwargs))

    def test_registered_is_not_active_even_with_fresh_windows_db_row(self):
        active, label = self.status(state=("C:/drive", 995, 0, "сканирование"), registration="selected")
        self.assertFalse(active)
        self.assertIn("не запущено", label)
        self.assertIn("зарегистрирован", label)
        self.assertIn("не подтверждает запуск", label)
        self.assertNotIn("идёт обход", label)

    def test_running_with_no_fresh_database_and_offline_history(self):
        active, label = self.status(running=True, state=("C:/drive", 900, 0, "сканирование"),
                                    registration="other", read_error=True)
        self.assertTrue(active)
        self.assertIn("нет свежего отклика", label)
        self.assertIn("другой папки", label)
        self.assertIn("не удалось прочитать", label)
        self.assertNotIn("идёт обход", label)

    def test_recent_heartbeat_and_real_observation_times(self):
        active, label = self.status(running=True, state=("C:/drive", 995, 0, "том недоступен, ожидается подключение"),
                                    latest_sample=700, latest_snapshot=500)
        self.assertTrue(active)
        self.assertIn("ожидается подключение", label)
        self.assertIn(f"последний замер места: {stamp(700)} (5 мин назад)", label)
        self.assertIn(f"последний снимок: {stamp(500)}", label)

    def test_status_notes_never_display_raw_errors_and_posix_can_check_heartbeat(self):
        active, label = self.status(windows=False, state=("/drive", 994, 0, "secret from raw exception"))
        self.assertTrue(active)
        self.assertNotIn("secret", label)
        active, label = self.status(running=True, state=("C:/drive", 999, 1, "сканирование"))
        self.assertTrue(active)
        self.assertIn("останавливается", label)

    def test_safe_scanner_exclusions_have_correct_group(self):
        for reason in (*INDIRECT_REASONS, "другой том", "ссылка на каталог"):
            self.assertEqual(skip_group(reason), "Исключено из обхода")
        self.assertEqual(skip_group("не каталог"), "Ссылка или смена пути")
