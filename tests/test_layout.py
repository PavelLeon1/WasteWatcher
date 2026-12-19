import os
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch
from pathlib import Path

from watcher.desktop import Window, fill, render_page
from watcher.history import History, PROJECT


class LayoutTest(unittest.TestCase):
    @patch("watcher.desktop.os", wraps=os)
    def test_controls_fit_and_navigation_survives_resize(self, platform):
        # Exercise the Windows-only controls even when running Tk under Linux.
        # Do not change the process's platform or touch the system shell.
        platform.name = "nt"
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            base = Path(directory)
            target = base / ("Длинное название папки " * 3).strip()
            target.mkdir()
            for scaling in (96, 120, 144, 192):
                with self.subTest(dpi=scaling):
                    win = tk.Tk()
                    win.withdraw()
                    # The off-screen high-DPI cases can exceed the physical monitor.
                    win.maxsize(3000, 2400)
                    win.tk.call("tk", "scaling", scaling/72)
                    ui = Window(win, History(base / "data"), target)
                    try:
                        # Keep a refresh from replacing the pagination fixture mid-resize.
                        win.after_cancel(ui.tick_timer)
                        ui.tick_timer = None
                        ui.accept(ui.fetch_job.result(timeout=10))
                        self.assertIn(str(ui.db.directory), ui.storage_label.cget("text"))
                        ui.help_button.invoke()
                        guide = win.children["guide"]
                        ui.help_button.invoke()
                        self.assertIs(win.children["guide"], guide)
                        guide.destroy()
                        with patch("watcher.desktop.os.startfile", create=True) as show:
                            ui.open_storage_button.invoke()
                            show.assert_called_once_with(ui.db.directory, "explore")
                        self.assertEqual(str(ui.change_rows.column("3", "anchor")), "e")
                        self.assertEqual(str(ui.hole_rows.column("3", "anchor")), "e")
                        self.assertEqual(str(ui.big_rows.heading("2", "anchor")), "e")
                        self.assertTrue(ui.file_changes.column("4", "stretch"))
                        self.assertTrue(ui.big_rows.column("4", "stretch"))
                        ui.period.set("Свой период")
                        ui.period_changed()
                        win.deiconify()
                        for width,height in ((1280,800),(800,570),(650,455),(int(1100*scaling/96),450)):
                            win.geometry(f"{width}x{height}+16000+16000")
                            win.update()
                            self.assertEqual(win.winfo_width(),width)
                            for tab in range(len(ui.sections)):
                                ui.nav_buttons[tab].invoke()
                                win.update()
                                self.assertEqual(ui.compact_nav.current(),tab)
                                self.assertEqual(ui.page_title.cget("text"), ui.sections[tab])
                                if ui.rail.winfo_ismapped():
                                    self.assertLessEqual(ui.rail.winfo_reqheight(), height)
                                if tab == 2:
                                    fill(ui.big_rows, [], "Нет крупных файлов")
                                    win.update()
                                    self.assertTrue(ui.big_rows.empty.winfo_ismapped())
                                    self.assertFalse(ui.big_rows.get_children())
                                    fill(ui.big_rows, [(str(i), "Кэш", "1 Б", "1 Б", str(target)) for i in range(130)])
                                    render_page(ui.big_rows, 100)
                                    win.update()
                                    self.assertFalse(ui.big_rows.empty.winfo_ismapped())
                                    self.assertEqual(ui.big_rows.offset, 100)
                                    for child in ui.big_rows.pager.winfo_children():
                                        self.assertGreaterEqual(child.winfo_width(), child.winfo_reqwidth())
                            for control in (ui.measure,ui.storage_button,ui.source,ui.watch_button,ui.help_button,ui.period_box,
                                            ui.login_check,ui.open_storage_button,ui.mode_buttons[0],ui.map_files):
                                parent = control.master
                                self.assertGreater(control.winfo_width(),1)
                                self.assertLessEqual(control.winfo_x()+control.winfo_width(),parent.winfo_width()+1)
                                if control.winfo_ismapped():
                                    self.assertLessEqual(control.winfo_rootx()-win.winfo_rootx()+control.winfo_width(),width)
                                self.assertLessEqual(control.winfo_y()+control.winfo_height(),parent.winfo_height()+1)
                            self.assertTrue(ui.compact_nav.winfo_ismapped() or ui.rail.winfo_ismapped())
                            self.assertGreater(ui.big_rows.column("1","minwidth"),55)
                    finally:
                        ui.jobs.shutdown(wait=True)
                        win.destroy()
