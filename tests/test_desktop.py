import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from watcher.desktop import Window, fill, render_page
from watcher.history import History, PROJECT
from watcher.scanning import Snapshot
from watcher.views import LAST_HOUR, LAST_TWO, YESTERDAY


class MapAndPeriodTest(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "drive"
        self.root.mkdir()
        self.db = History(base / "state")
        self.win = tk.Tk()
        self.win.withdraw()
        self.addCleanup(self.win.destroy)
        self.ui = Window(self.win, self.db, self.root)
        self.addCleanup(self.ui.jobs.shutdown, wait=True)
        self.ui.fetch_job.result(timeout=10)
        self.ui.fetch_job = None

    def test_old_volume_snapshot_uses_original_time_range_and_warns_on_first_boundary(self):
        ui = self.ui
        ui.root = Path(self.root.anchor)
        volume = str(ui.root.stat().st_dev)
        now = time.time()
        mib = 1024**2
        for at in (now-600, now-60):
            self.db.save(Snapshot(str(ui.root), volume, at-150, at, 800*mib,
                                  folders={".": [0,0,0], "data": [200*mib,200*mib,1]}))
        self.db.sample(ui.root, volume, now-700, 100*mib)
        ui.period_settings = LAST_TWO, "", ""
        with patch("watcher.desktop.volume_space", return_value=(1200*mib, 300*mib)):
            ui.request()
            ui.accept(ui.fetch_job.result(timeout=10))
        self.assertIn("Начало", ui.quality.cget("text"))
        self.assertIn("700.0 МиБ", ui.quality.cget("text"))
        self.assertIn("Оценка", ui.map_help.cget("text"))
        self.assertEqual(ui.unaccounted, 200*mib)
        self.assertEqual(ui.map_rows.rows[-1][0], "Неучтённое пространство")
        self.assertEqual(ui.map_direct, 0)
        ui.move("map", "data")
        self.assertEqual(ui.unaccounted, 0)
        ui.map_mode.set("Прирост")
        ui.move("map", ".")
        self.assertEqual(ui.unaccounted, 0)

    def test_balance_is_separate_from_folders_and_hidden_in_subfolders(self):
        ui = self.ui
        ui.root = Path(self.root.anchor)
        volume = str(ui.root.stat().st_dev)
        now = time.time()
        self.db.save(Snapshot(str(ui.root), volume, now-10, now, 200, capacity=1000,
                              folders={".": [0,0,0], "data": [500,500,1]},
                              extra_allocations={"Файл подкачки": 120}, package_bytes=80))
        ui.request()
        ui.accept(ui.fetch_job.result(timeout=10))
        self.assertEqual(ui.unaccounted, 180)
        self.assertIn(("Файл подкачки", "120 Б"), ui.map_rows.rows)
        self.assertIn("800 Б", ui.map_label.cget("text"))
        with patch("watcher.desktop.messagebox.showinfo") as info:
            ui.balance_button.invoke()
            self.assertIn("WindowsApps — 80 Б", info.call_args.args[1])
        ui.move("map", "data")
        self.assertEqual(ui.map_extras, {})
        self.assertTrue(ui.balance_button.instate(["disabled"]))

    def test_diagnostic_action_requires_confirmation_and_starts_only_on_drive(self):
        ui = self.ui
        ui.map_page()
        self.assertTrue(ui.diagnostic_button.instate(["disabled"]))
        ui.root = Path(self.root.anchor)
        ui.map_page()
        with (patch("watcher.desktop.messagebox.askokcancel", side_effect=[False, True]),
              patch.object(ui, "capture") as capture):
            ui.diagnostic_button.invoke()
            capture.assert_not_called()
            ui.diagnostic_button.invoke()
            capture.assert_called_once_with(extended=True)
        ui.map_mode.set("Прирост")
        ui.map_page()
        self.assertTrue(ui.diagnostic_button.instate(["disabled"]))

    def test_map_repaints_do_not_register_callbacks_and_clicks_use_current_tiles(self):
        ui, win = self.ui, self.win
        win.geometry("1100x780+16000+16000")
        win.deiconify()
        ui.tabs.select(1)
        win.update()
        ui.map_items = [(f"folder-{i}", 1) for i in range(16)]
        ui.map_direct = 0
        ui.paint_map()
        c = ui.canvas
        registered = tuple(c._tclCommands)
        for _ in range(1000):
            ui.paint_map()
        self.assertEqual(tuple(c._tclCommands), registered)
        self.assertEqual(len(ui.tile_paths), 16)

        def click(x, y):
            c.event_generate("<Motion>", x=x, y=y)
            c.event_generate("<ButtonPress-1>", x=x, y=y)
            c.event_generate("<ButtonRelease-1>", x=x, y=y)

        with patch.object(ui, "move") as move, patch.object(ui, "show_map_files") as files:
            ui.map_items = [("new-path", 100)]
            ui.paint_map()
            click(10, 10)  # label
            click(c.winfo_width()//2, c.winfo_height()//2)  # rectangle
            self.assertEqual(move.call_count, 2)
            move.assert_called_with("map", "new-path")
            ui.map_items = []
            ui.map_direct = 1
            ui.has_pair = True
            ui.paint_map()
            click(10, 10)
            files.assert_called_once_with()
            ui.map_direct = 0
            ui.paint_map()
            self.assertFalse(ui.tile_paths)
            click(10, 10)
            self.assertEqual(move.call_count, 2)

    def test_last_two_uses_matching_snapshots_and_graph_interval(self):
        ui = self.ui
        now = time.time()
        self.assertIn(YESTERDAY, ui.period_box.cget("values"))
        volume = str(self.root.stat().st_dev)

        def select(period):
            ui.period.set(period)
            ui.period_changed()
            ui.request()
            ui.accept(ui.fetch_job.result(timeout=10))
            ui.fetch_job = None

        def save(at, value, target=self.root, drive=volume):
            self.db.save(Snapshot(str(target), drive, at-1, at, 1000-value,
                                  folders={".": [value, value, 1]}))

        self.db.sample(self.root, volume, now-9000, 1000)
        select(LAST_TWO)
        self.assertIn("нет снимков", ui.usage_area.cget("text"))
        self.assertEqual(float(ui.usage_bar.cget("value")), 0)
        self.assertEqual(ui.samples, [])
        self.assertIsNone(ui.snapshot)
        save(now-8500, 10)
        select(LAST_TWO)
        self.assertIn("один снимок", ui.usage_area.cget("text"))
        self.assertFalse(ui.has_pair)
        self.assertEqual(ui.samples, [(now-8500, 990)])
        save(now-4050, 30)
        self.db.sample(self.root, volume, now-1000, 955)
        save(now-30, 70)
        save(now-20, 200, drive="other-volume")
        save(now-10, 300, target=self.root / "other-folder")
        self.db.sample(self.root, volume, now-5, 920)
        select(LAST_HOUR)
        self.assertTrue(ui.has_pair)
        self.assertEqual(ui.direct["."], (30, 70))
        self.assertIn("всего: 5", ui.usage_label.cget("text"))
        self.assertIn("в области: 3", ui.usage_area.cget("text"))
        self.assertGreater(float(ui.usage_bar.cget("value")), 0)
        self.assertIn("1 ч 7 мин", ui.detail.cget("text"))
        self.assertIn("не итог за час", ui.detail.cget("text"))
        self.assertEqual(ui.samples[0], (now-1000, 955))
        self.assertEqual(ui.samples[-1], (now-5, 920))
        select(LAST_TWO)
        self.assertTrue(ui.has_pair)
        self.assertEqual(ui.direct["."], (30, 70))
        self.assertEqual(ui.samples, [(now-4050, 970), (now-1000, 955), (now-30, 930)])
        save(now-1, 80)
        ui.request()
        ui.accept(ui.fetch_job.result(timeout=10))
        self.assertEqual(ui.direct["."], (70, 80))
        self.assertEqual(ui.samples, [(now-30, 930), (now-5, 920), (now-1, 920)])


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
