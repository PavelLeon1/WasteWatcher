"""Canvas drawing contracts; no display, Windows drive or background monitor required."""
import tkinter as tk
import unittest
from unittest.mock import Mock

from watcher.appearance import ACCENT
from watcher.figures import MAP_MODES, UNACCOUNTED, paint_map, plot
from watcher.views import size


def drawing(width=900, height=148, scale=1):
    canvas = Mock(spec=tk.Canvas)
    canvas.winfo_width.return_value = width * scale
    canvas.winfo_height.return_value = height * scale
    canvas.winfo_fpixels.return_value = 96 * scale
    font = Mock()
    font.metrics.return_value = 17 * scale
    font.measure.side_effect = lambda text: len(text) * 8 * scale
    font.copy.return_value = font
    return canvas, font


def labels(canvas):
    return [call.kwargs["text"] for call in canvas.create_text.call_args_list]


class HistoryFigureTest(unittest.TestCase):
    def test_empty_single_and_flat_readings(self):
        for samples in ([], [(1, 200)], [(1, 200), (2, 200)]):
            c, font = drawing()
            plot(c, samples, set(), font)
            self.assertTrue(labels(c))
            self.assertEqual(labels(c).count(size(200)), int(bool(samples)))
            self.assertEqual(c.create_oval.call_count, int(bool(samples)))
            c.create_polygon.assert_not_called()
            if len(samples) < 2:
                c.create_line.assert_not_called()

    def test_gaps_split_area_and_line_at_actual_observation_times(self):
        c, font = drawing()
        samples = [(100, 8), (160, 12), (640, 9), (700, 8)]
        left, right = plot(c, samples, {640}, font)
        traces = [call.args for call in c.create_line.call_args_list if call.kwargs["fill"] == ACCENT]
        self.assertEqual(len(traces), 2)
        self.assertEqual(c.create_polygon.call_count, 2)
        for trace, fill, start, end in zip(traces, c.create_polygon.call_args_list, [0, .9], [.1, 1]):
            self.assertAlmostEqual(trace[0][0], left + (right-left)*start)
            self.assertAlmostEqual(trace[-1][0], left + (right-left)*end)
            self.assertEqual(fill.args[1:-1], trace)

    def test_nearly_equal_values_keep_readable_range(self):
        c, font = drawing()
        plot(c, [(10, 2**30), (11, 2**30 + 1)], set(), font)
        self.assertIn("−1 Б от макс.", labels(c))
        self.assertEqual(labels(c).count(size(2**30)), 1)

    def test_timestamps_are_distinct_and_fit_at_multiple_scales(self):
        for width, scale in ((245, 1), (450, 1.5), (1024, 2)):
            for span in (.2, 2, 1800, 90000):
                c, font = drawing(width=width, scale=scale)
                left, right = plot(c, [(10, 1), (10+span, 2)], set(), font)
                seen, intervals = set(), []
                for call in c.create_text.call_args_list:
                    text = call.kwargs["text"]
                    if ":" not in text:
                        continue
                    self.assertNotIn(text, seen)
                    seen.add(text)
                    length = font.measure(text)
                    start = call.args[0] - {"w": 0, "e": length}.get(call.kwargs.get("anchor"), length/2)
                    intervals.append((start, start + length))
                self.assertTrue(seen)
                previous = left
                for start, end in sorted(intervals):
                    self.assertGreaterEqual(start, previous)
                    self.assertLessEqual(end, right)
                    previous = end


class FolderFigureTest(unittest.TestCase):
    def test_extra_is_separate_and_only_in_balance_mode(self):
        c, font = drawing()
        paths = paint_map(c, [("app", 50)], 0, MAP_MODES[0], font, 100, 150)
        self.assertEqual(list(paths.values()), [None, None, "app"])
        self.assertIn("Дополнительно учтено", labels(c))
        paths = paint_map(c, [("app", 50)], 0, MAP_MODES[1], font, 100, 150)
        self.assertEqual(list(paths.values()), ["app"])

    def test_volume_remainder_is_separate_from_folders_and_has_no_destination(self):
        c, font = drawing(1400, 480)
        paths = paint_map(c, [("folder", 300)], 100, MAP_MODES[0], font, 600)
        self.assertIn(UNACCOUNTED, labels(c))
        self.assertEqual(list(paths.values()), [None, "folder", ""])
        self.assertIn(size(600), labels(c))
        paths = paint_map(c, [("folder", 300)], 100, MAP_MODES[1], font, 600)
        self.assertEqual(list(paths.values()), ["folder", ""])

    def test_paths_aggregate_and_direct_files_preserve_hit_tags(self):
        c, font = drawing(width=1200, height=400)
        items = [(f"folder-{i}", 100) for i in range(18)]
        paths = paint_map(c, items + [("empty", 0)], 100, MAP_MODES[0], font)
        self.assertEqual(list(paths.values()), [key for key, _ in items[:16]] + [None, ""])
        self.assertIn(size(200), labels(c))
        self.assertIn("Файлы папки", labels(c))
        self.assertEqual(set(paths), {call.kwargs["tags"] for call in c.create_rectangle.call_args_list})
        for label in c.create_text.call_args_list:
            self.assertIn(label.kwargs["tags"], paths)
        self.assertEqual(paint_map(c, [], 0, MAP_MODES[0], font), {})

    def test_growth_and_loss_use_signs_and_keep_full_paths_for_short_labels(self):
        path = "Users/" + "Длинное имя папки " * 12
        for mode, prefix in zip(MAP_MODES, ("", "+", "−")):
            c, font = drawing(width=180, scale=2)
            paths = paint_map(c, [(path, 512)], 0, mode, font)
            self.assertEqual(paths, {"tile0": path})
            self.assertIn(prefix + size(512), labels(c))
            self.assertTrue(labels(c)[0].endswith("…"))
            self.assertLess(font.measure(labels(c)[0]), c.winfo_width())
