import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path

from watcher.desktop import Window, fill, render_page
from watcher.history import History, PROJECT


class DesktopTest(unittest.TestCase):
    def test_two_measurements_and_drilldown(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            base = Path(directory)
            root = base / "disk"
            folder = root / "Cache"
            folder.mkdir(parents=True)
            file = folder / "example"
            file.write_bytes(b"a" * 8192)
            db = History(base / "state")
            win = tk.Tk()
            win.withdraw()
            errors = []
            win.report_callback_exception = lambda kind, exc, trace: errors.append(exc)
            ui = Window(win, db, root)
            # Map the widgets off-screen to exercise layout and Canvas drawing.
            win.geometry("1000x710+16000+16000")
            win.deiconify()
            def wait_for(condition):
                limit = time.monotonic() + 8
                while time.monotonic() < limit:
                    win.update()
                    if condition():
                        return
                    time.sleep(.02)
                self.fail("UI timeout: " + str(ui.status.cget("text")))
            try:
                ui.capture()
                wait_for(lambda: ui.snapshot is not None)
                self.assertIn("disabled", ui.mode_buttons[1].state())
                first = ui.snapshot.finished
                with file.open("ab") as stream:
                    stream.write(b"b" * 65536)
                ui.capture()
                wait_for(lambda: ui.snapshot.finished != first)
                self.assertEqual(ui.changed_items[0][0], "Cache")
                self.assertEqual(len(ui.file_changes.get_children()), 1)
                ui.map_mode.set("Прирост")
                ui.map_page()
                self.assertEqual(ui.map_items[0][0], "Cache")
                ui.map_mode.set("Уменьшение")
                ui.map_page()
                self.assertFalse(ui.map_items)
                ui.map_mode.set("Прирост")
                ui.move("map", "Cache")
                ui.show_map_files()
                self.assertEqual(ui.tabs.select(), str(ui.changed_tab))
                self.assertEqual(ui.file_changes.rows[0][-1], str(file))
                ui.big_rows.selection_set(ui.big_rows.get_children()[0])
                win.update()
                self.assertEqual(ui.big_path.get(), str(file))
                ui.move("change", "Cache")
                self.assertEqual(len(ui.change_rows.get_children()), 1)
                ui.move("map", "Cache")
                self.assertIn("Cache", str(ui.map_label.cget("text")))
                self.assertTrue(ui.review_rows.get_children())
                ui.period.set("7 дней")
                ui.period_changed()
                wait_for(lambda: ui.cache_key is not None)
                self.assertGreater(ui.graph.winfo_width(), 300)
                ui.period.set("С запуска Windows")
                ui.period_changed()
                wait_for(lambda: ui.cache_key is not None)
                self.assertIn("Запуск Windows", ui.observed_period.cget("text"))
                self.assertIn("Доступные замеры", ui.observed_period.cget("text"))
                self.assertTrue(ui.graph.find_all())
                ui.tabs.select(1)
                win.update()
                self.assertTrue(ui.canvas.find_all())
                ui.show_history_map()
                self.assertEqual(ui.map_mode.get(), "Прирост")
                ui.snapshot.holes = {"X": {"tree:нет доступа":1}, "Y": {"files:ошибка ОС (5)":3}}
                ui.skip_filter.set("Нет доступа")
                ui.coverage_page()
                self.assertEqual(ui.hole_rows.rows, [("X", "Вся ветвь", "нет доступа", 1)])
                fill(ui.big_rows, [(str(i), "Кэш", "1 Б", "1 Б", str(root / str(i))) for i in range(130)])
                render_page(ui.big_rows, 100)
                ui.big_rows.selection_set(ui.big_rows.get_children()[0])
                win.update()
                self.assertEqual(ui.big_path.get(), str(root / "100"))
                self.assertFalse(errors, errors)
            finally:
                ui.stop.set()
                ui.jobs.shutdown(wait=True)
                win.destroy()
