import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from watcher import platform_io, scanning


class PaceTests(unittest.TestCase):
    def test_sustained_overload_limits_even_mains_until_stable_cooldown(self):
        for mode in ("auto", "adaptive", "quiet"):
            with patch.object(scanning, "load_sample", return_value=(0, 100, True)):
                pace = scanning.BackgroundPace(Mock(), mode)

            def update(load):
                idle, total, _ = pace.sample
                pace._update_budget((idle + 100 - load, total + 100, True))

            for load in (99, 97, 84, 85, 95):
                update(load)
                self.assertFalse(pace.overloaded)
                if mode == "auto":
                    self.assertEqual(pace.budget, 1)
            for load in (88, 82, 70, 60, 75, 50, 20, 40, 30):
                update(load)
                self.assertTrue(pace.overloaded)
                self.assertEqual(pace.budget, .20)
            update(70)
            self.assertFalse(pace.overloaded)
            self.assertEqual(pace.limited_samples, 9)
            self.assertEqual(pace.peak_load, 99)
            self.assertEqual(pace.budget, 1 if mode == "auto" else .25)

    def test_missing_counters_do_not_count_as_recovery(self):
        with patch.object(scanning, "load_sample", return_value=(0, 0, True)):
            pace = scanning.BackgroundPace(Mock(), "auto")
        for i in range(1, 4):
            pace._update_budget((0, i, True))
        for sample in [None, (1, 1, True), (2, 1, True), (999, 2, True)]:
            pace._update_budget(sample)
        self.assertTrue(pace.overloaded)
        self.assertEqual(pace.budget, .2)

    def test_budget_respects_load_power_and_available_cores(self):
        previous = (1000, 2000, True)
        for sample, cores, expected in [
            ((1090, 2100, True), 8, .75),
            ((1090, 2100, False), 8, .55),
            ((1050, 2100, True), 8, .40),
            ((1030, 2100, True), 8, .25),
            ((1090, 2100, True), 4, .40),
            ((1090, 2100, True), 1, .25),
            ((1101, 2100, True), 8, .25),
            ((999, 2100, True), 8, .25),
            (previous, 8, .25),
            (None, 8, .25),
        ]:
            with self.subTest(sample=sample, cores=cores):
                self.assertEqual(scanning._cpu_budget(previous, sample, cores), expected)
        self.assertEqual(scanning._cpu_budget(None, previous, 8), .25)

    @unittest.skipUnless(os.name == "nt", "Windows power status")
    def test_win32_counters_and_power_saving(self):
        def read_times(idle, kernel, user):
            idle._obj.dwLowDateTime = 15
            kernel._obj.dwLowDateTime = 25
            user._obj.dwHighDateTime = 1
            return True

        with (patch.object(platform_io, "power_status") as power,
              patch.object(platform_io, "system_times", side_effect=read_times) as times):
            power.return_value = False
            self.assertIsNone(platform_io.load_sample())
            for ac, charge, saver, valid in [(0, 25, 0, False), (0, 255, 0, False),
                                             (255, 80, 0, False), (1, 90, 1, False),
                                             (0, 26, 0, True), (1, 255, 0, True)]:
                def status(ptr):
                    ptr._obj.ac, ptr._obj.percent, ptr._obj.saver = ac, charge, saver
                    return True

                power.side_effect = status
                expected = (15, 2**32 + 25, bool(ac)) if valid else None
                self.assertEqual(platform_io.load_sample(), expected)
            self.assertEqual(times.call_count, 2)
            times.side_effect = None
            times.return_value = False
            self.assertIsNone(platform_io.load_sample())

    def test_adapts_once_per_second_and_counts_io_as_idle(self):
        stop = Mock()
        stop.wait.return_value = False
        with (patch.object(scanning, "load_sample", side_effect=[(0, 0, True), (90, 100, True), None]) as read,
              patch("watcher.scanning.time.monotonic", side_effect=[0, .1, .1, 1, 1, 1.04, 1.04, 2, 2]),
              patch("watcher.scanning.time.thread_time", side_effect=[0, .01, .01, .1, .1, .14, .14, .2, .2])):
            pace = scanning.BackgroundPace(stop)
            pace.cores = 8
            for _ in range(32 * 4):
                pace.checkpoint()
            self.assertEqual(read.call_count, 3)
            stop.wait.assert_called_once()
            self.assertAlmostEqual(stop.wait.call_args.args[0], .04 / .75 - .04)
            self.assertEqual((pace.slow, pace.medium, pace.fast), (1, 0, 1))
            self.assertEqual(pace.budget, .25)

    def test_candidate_precedence_and_boundaries(self):
        month = 30 * 86400
        big = 256 * scanning.MIB
        for folder, name, size, age, reason in [
            ("Windows/Temp/Cache", "x", big, 0, ""),
            ("Temp/GPUCache", "x", 1, 0, "Файл в каталоге кэша"),
            ("TMP", "x", 1, 0, "Файл во временной папке"),
            ("Downloads", "a.MSI", 1, month - 1, ""),
            ("Загрузки", "a.EXE", big, month, "Установщик в загрузках старше 30 дней"),
            ("Data", "a.DLL", big, 0, ""),
            ("Data", "a.bin", big, 0, "Крупный файл · от 256 МиБ"),
        ]:
            rules = scanning._folder_rules(Path(folder))
            self.assertEqual(scanning._file_reason(name, size, 0, age, rules), reason)
