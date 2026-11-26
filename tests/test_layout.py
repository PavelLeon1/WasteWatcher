import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch
from pathlib import Path

from watcher.desktop import Window
from watcher.history import History, PROJECT


class LayoutTest(unittest.TestCase):
    def test_controls_fit_and_navigation_survives_resize(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            base = Path(directory)
            target = base / ("Длинное название папки " * 3).strip()
            target.mkdir()
            for scaling in (96, 144, 192):
                with self.subTest(dpi=scaling):
                    win = tk.Tk()
                    win.withdraw()
                    win.tk.call("tk", "scaling", scaling/72)
                    ui = Window(win, History(base / "data"), target)
                    try:
                        self.assertIn(str(ui.db.directory), ui.storage_label.cget("text"))
                        ui.help_button.invoke()
                        guide = win.children["guide"]
                        ui.help_button.invoke()
                        self.assertIs(win.children["guide"], guide)
                        guide.destroy()
                        with patch("watcher.desktop.os.startfile") as show:
                            ui.open_storage_button.invoke()
                            show.assert_called_once_with(ui.db.directory, "explore")
                        ui.period.set("Свой период")
                        ui.period_changed()
                        win.deiconify()
                        for width,height in ((1280,800),(800,570)):
                            win.geometry(f"{width}x{height}+16000+16000")
                            win.update()
                            self.assertEqual(win.winfo_width(),width)
                            for tab in range(len(ui.sections)):
                                ui.tabs.select(tab)
                                win.update()
                                self.assertEqual(ui.compact_nav.current(),tab)
                            for control in (ui.measure,ui.storage_button,ui.source,ui.watch_button,ui.help_button,ui.period_box,
                                            ui.login_check,ui.open_storage_button,ui.mode_buttons[0],ui.map_files):
                                parent = control.master
                                self.assertGreater(control.winfo_width(),1)
                                self.assertLessEqual(control.winfo_x()+control.winfo_width(),parent.winfo_width()+1)
                                self.assertLessEqual(control.winfo_y()+control.winfo_height(),parent.winfo_height()+1)
                            self.assertTrue(ui.compact_nav.winfo_ismapped() or ui.rail.winfo_ismapped())
                            self.assertGreater(ui.big_rows.column("1","minwidth"),55)
                    finally:
                        ui.jobs.shutdown(wait=True)
                        win.destroy()
