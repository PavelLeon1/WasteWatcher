from bisect import bisect_left
import os
import queue
import sqlite3
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from .appearance import BG, INK, MUTED, NAV, NAV_TEXT, ACCENT, brand, decorate, flow, gradient, px, scroll_page, show_full_cells
from .history import Busy, setup_log
from .help_dialog import show_help
from .monitor import set_startup, start_background, startup_commands, startup_value
from .platform_io import checked_root, monitor_running, signal_monitor
from .recovery import log_failure
from .scanning import Cancelled, LinkCoverage, subtree_sizes
from .views import (LAST_HOUR, LAST_TWO, YESTERDAY, bounds, chart_points, child_index, comparison_index,
                    comparison_note, file_differences, file_kind, folder_changes, history_usage_summary,
                    link_notice, observation_status, observation_summary, observer_fresh, signed, size,
                    skip_group, stamp, tiles)

COLORS = ["#2e5488", "#2c67a2", "#35567a", "#385b9b", "#366287", "#475b84"]
MAP_MODES = ("Занято сейчас", "Прирост", "Уменьшение")


def table(parent, columns):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    names = [str(i) for i in range(len(columns))]
    view = ttk.Treeview(frame, columns=names, show="headings", selectmode="browse", height=5)
    heading = font.Font(parent, font=("Segoe UI",10,"bold"))
    for i, (title, width) in enumerate(columns):
        view.heading(str(i), text=title, anchor="w")
        minimum = heading.measure(title) + px(parent, 22)
        view.column(str(i), width=max(px(parent,width), minimum), minwidth=minimum, stretch=i == 0)
    ybar = ttk.Scrollbar(frame, command=view.yview)
    xbar = ttk.Scrollbar(frame, orient="horizontal", command=view.xview)
    def scrollbar(bar, first, last):
        bar.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            bar.grid_remove()
        elif not bar.winfo_manager():
            bar.grid()
    view.configure(yscrollcommand=lambda a,b: scrollbar(ybar,a,b), xscrollcommand=lambda a,b: scrollbar(xbar,a,b))
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    view.grid(row=0, column=0, sticky="nsew")
    ybar.grid(row=0, column=1, sticky="ns")
    xbar.grid(row=1, column=0, sticky="ew")
    view.rows, view.offset = [], 0
    view.pager = ttk.Frame(frame)
    view.page_info = ttk.Label(view.pager)
    view.page_info.pack(side="left")
    view.tag_configure("stripe", background="#f2f6fc")
    def details(event):
        iid = view.identify_row(event.y) if event.type == tk.EventType.ButtonPress else view.focus()
        if not iid:
            return
        view.selection_set(iid)
        row = view.rows[view.offset + view.index(iid)]
        popup = tk.Toplevel(view)
        popup.title("WasteWatcher · сведения о строке")
        popup.transient(view.winfo_toplevel())
        panel = ttk.Frame(popup, padding=14)
        panel.pack(fill="both", expand=True)
        text = tk.Text(panel, wrap="word", width=56, height=14, padx=10, pady=8, relief="flat", font=("Segoe UI",10))
        scroll = ttk.Scrollbar(panel, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        text.tag_configure("title", foreground=ACCENT, font=("Segoe UI",10,"bold"))
        for (title, _), value in zip(columns, row):
            text.insert("end", title+"\n", "title")
            text.insert("end", str(value)+"\n\n")
        text.configure(state="disabled")
        popup.bind("<Escape>", lambda e: popup.destroy())
    view.bind("<Button-3>", details)
    view.bind("<F2>", details)
    show_full_cells(view)
    for caption, step in (("‹ Назад", -100), ("Далее ›", 100)):
        ttk.Button(view.pager, text=caption, command=lambda s=step: render_page(view, view.offset+s)).pack(side="left", padx=3)
    return view


def fill(view, rows):
    view.rows = list(rows)
    render_page(view, 0)


def render_page(view, start):
    count = len(view.rows)
    view.offset = max(0, min(start, (max(0, count-1)//100)*100))
    view.delete(*view.get_children())
    for index, row in enumerate(view.rows[view.offset:view.offset+100]):
        view.insert("", "end", values=row, tags=("stripe",) if index % 2 else ())
    if count > 100:
        view.page_info.configure(text=f"{view.offset+1}–{min(view.offset+100,count)} из {count}")
        view.pager.grid(row=2, column=0, sticky="w")
    else:
        view.pager.grid_remove()


def path_details(parent, view):
    bar = row_frame(parent)
    ttk.Label(bar, text="Полный путь").pack(side="left", padx=(0, 8))
    value = tk.StringVar()
    ttk.Entry(bar, textvariable=value, state="readonly").pack(side="left", fill="x", expand=True)
    def select(event=None):
        selection = view.selection()
        value.set(view.rows[view.offset+view.index(selection[0])][-1] if selection else "")
    view.bind("<<TreeviewSelect>>", select)
    def copy():
        if value.get():
            view.clipboard_clear()
            view.clipboard_append(value.get())
    ttk.Button(bar, text="Копировать", command=copy).pack(side="left", padx=(6, 0))
    return value


def row_frame(parent):
    frame = ttk.Frame(parent)
    frame.pack(fill="x", pady=4)
    return frame


class Window:
    def __init__(self, window, history, root, explicit_storage=False):
        self.win, self.db = window, history
        self.root = checked_root(root)
        self.jobs = ThreadPoolExecutor(max_workers=2)
        self.events = queue.SimpleQueue()
        self.stop = threading.Event()
        self.scan_job = self.fetch_job = None
        self.tick_timer = self.button_timer = self.starting_monitor = None
        self.closing = False
        self.next_history = None
        self.startup_directory = history.directory if explicit_storage else None
        self.revision = 0
        self.cache_key = self.snapshot = None
        self.samples = []
        self.gaps = set()
        self.folder_children, self.change_children, self.movement = {}, {}, {}
        self.has_pair = False
        self.file_scope = "."
        self.file_rows = []
        self.sizes, self.changes, self.direct = {}, {}, {}
        self.map_path = self.change_path = "."
        self.win.title("WasteWatcher · история диска")
        decorate(window)
        sw, sh = window.winfo_screenwidth(), window.winfo_screenheight()
        window.geometry(f"{min(px(window,1190),sw-40)}x{min(px(window,780),sh-90)}")
        window.minsize(min(px(window,520),650,sw-40), min(px(window,390),450,sh-90))
        backdrop = gradient(window)
        backdrop.pack(fill="both", expand=True)
        self.rail = gradient(backdrop)
        self.rail.pack(side="left", fill="y")
        identity = tk.Frame(self.rail, bg=NAV)
        identity.pack(fill="x", padx=12, pady=(18,24))
        brand(identity).pack(side="left")
        tk.Label(identity, text="WasteWatcher", font=("Segoe UI",14,"bold"), fg="white", bg=NAV).pack(side="left", padx=4)
        surface = ttk.Frame(backdrop)
        surface.pack(side="left", fill="both", expand=True, padx=8, pady=8)
        page = ttk.Frame(scroll_page(surface), padding=(14, 10))
        page.pack(fill="both", expand=True)
        top = row_frame(page)
        self.page_title = ttk.Label(top, text="История", font=("Segoe UI", 21, "bold"))
        self.page_title.pack(side="left")
        self.help_button = ttk.Button(top, text="Как пользоваться", command=lambda: show_help(window, self.db.directory))
        self.help_button.pack(side="right")
        self.compact_nav = ttk.Combobox(top, state="readonly", width=21)
        self.indicator = ttk.Label(page, foreground=ACCENT)
        self.indicator.pack(fill="x", pady=(0,5))
        locations = ttk.Frame(page, style="Surface.TFrame", padding=(10,5))
        locations.pack(fill="x", pady=(2,6))
        locations.columnconfigure(0, weight=1)
        self.source_label = ttk.Label(locations, style="Surface.TLabel")
        self.source_label.grid(row=0,column=0,sticky="ew")
        self.storage_label = ttk.Label(locations, style="Surface.TLabel", text=f"Снимки и журналы   {history.directory}")
        self.storage_label.grid(row=2,column=0,sticky="ew")
        ttk.Separator(locations).grid(row=1,column=0,columnspan=2,sticky="ew",pady=3)
        self.source = ttk.Button(locations, text="Выбрать папку", style="Quiet.TButton", command=self.choose)
        self.source.grid(row=0,column=1,sticky="e")
        storage_actions = ttk.Frame(locations, style="Surface.TFrame")
        storage_actions.grid(row=2,column=1,sticky="e")
        self.open_storage_button = ttk.Button(storage_actions, text="Открыть", style="Quiet.TButton", command=self.open_storage)
        if os.name == "nt":
            self.open_storage_button.pack(side="left")
        self.storage_button = ttk.Button(storage_actions, text="Сменить…", style="Quiet.TButton", command=self.storage_settings)
        self.storage_button.pack(side="left")
        def wrap_paths(event):
            width = max(50, event.width - storage_actions.winfo_reqwidth() - px(page,42))
            for label in (self.source_label, self.storage_label):
                label.configure(wraplength=width)
        locations.bind("<Configure>", wrap_paths)
        controls = row_frame(page)
        self.measure = ttk.Button(controls, text="Сделать снимок", style="Accent.TButton", command=self.capture)
        self.measure.pack(side="left", padx=6)
        self.watch_button = ttk.Button(controls, command=self.watch)
        self.watch_button.pack(side="left")
        self.login = tk.BooleanVar()
        self.login_check = ttk.Checkbutton(controls, text="Запускать фон при входе в Windows", variable=self.login, command=self.toggle_login)
        if os.name == "nt":
            self.login_check.pack(side="right")
        toolbar = [self.measure, self.watch_button]
        if os.name == "nt":
            toolbar.append(self.login_check)
        self.arrange_controls = flow(controls, toolbar)

        self.tabs = ttk.Notebook(page, style="Pages.TNotebook")
        self.sections, self.nav_buttons = [], []
        def tab(text):
            frame = ttk.Frame(self.tabs, padding=10)
            self.tabs.add(frame, text=text)
            self.sections.append(text)
            button = tk.Button(self.rail, text=text, anchor="w", relief="flat", borderwidth=0, highlightthickness=0,
                               cursor="hand2", padx=12, pady=7, font=("Segoe UI",10), bg=NAV, fg=NAV_TEXT,
                               activebackground="#305e98", activeforeground="white", command=lambda: self.tabs.select(frame))
            button.pack(fill="x", padx=12, pady=2)
            self.nav_buttons.append(button)
            return frame
        hist = tab("История")
        current = tab("Карта папок")
        big = tab("Крупные файлы")
        changed = tab("Изменения файлов")
        review = tab("На проверку")
        coverage = tab("Доступ и пропуски")
        self.compact_nav.configure(values=self.sections)
        self.compact_nav.bind("<<ComboboxSelected>>", lambda e: self.tabs.select(self.compact_nav.current()))
        self.tabs.bind("<<NotebookTabChanged>>", self.section_changed)
        self.wide = self.narrow_header = None
        def responsive(event):
            if event.widget is not window:
                return
            wide = event.width >= px(window, 1050)
            narrow = event.width < px(window, 575)
            if (wide,narrow) == (self.wide,self.narrow_header):
                return
            self.wide,self.narrow_header = wide,narrow
            self.compact_nav.pack_forget()
            self.page_title.pack_forget()
            self.help_button.pack_forget()
            self.page_title.pack(side="top" if narrow else "left", anchor="w")
            self.help_button.pack(side="top" if narrow else "right", anchor="w")
            if wide:
                self.rail.pack(before=surface, side="left", fill="y")
            else:
                self.rail.pack_forget()
                self.compact_nav.pack(side="top" if narrow else "right", anchor="w", padx=4)
            self.section_changed()
        window.bind("<Configure>", responsive, add="+")
        periodbar = row_frame(page)
        ttk.Label(periodbar, text="Период", foreground=MUTED).pack(side="left", padx=(0, 8))
        self.period = tk.StringVar(value="Сегодня")
        periods = ["Сегодня", YESTERDAY, LAST_HOUR, LAST_TWO, "7 дней", "30 дней", "Свой период"]
        if os.name == "nt":
            periods.insert(1, "С запуска Windows")
        self.period_box = ttk.Combobox(periodbar, width=23, state="readonly", textvariable=self.period, values=periods)
        self.period_box.pack(side="left")
        self.period_box.bind("<<ComboboxSelected>>", self.period_changed)
        self.dates = ttk.Frame(page)
        self.periodbar = periodbar
        self.start, self.end = tk.StringVar(value=str(date.today())), tk.StringVar(value=str(date.today()))
        for label, variable in (("С", self.start), ("по", self.end)):
            group = ttk.Frame(self.dates)
            ttk.Label(group, text=label).pack(side="left", padx=4)
            ttk.Entry(group, width=17, textvariable=variable).pack(side="left")
        ttk.Button(self.dates, text="Применить", command=self.apply_dates)
        flow(self.dates, self.dates.winfo_children())
        self.tabs.pack(fill="both", expand=True, pady=(8, 4))
        self.metric = ttk.Label(hist, text="Загрузка истории…", font=("Segoe UI", 16, "bold"))
        self.metric.pack(anchor="w", pady=(5, 0))
        self.detail = ttk.Label(hist, foreground=MUTED, wraplength=950)
        self.detail.pack(anchor="w")
        self.graph_title = ttk.Label(hist, text="Свободное место на томе", foreground=MUTED)
        self.graph_title.pack(anchor="w", pady=(5, 0))
        self.graph = tk.Canvas(hist, height=px(window,145), bg="white", highlightthickness=0)
        self.chart_font = font.nametofont("TkDefaultFont", root=window)
        self.axis = (0, 1)
        self.graph.pack(fill="x", pady=6)
        self.observed_period = ttk.Label(hist, foreground=MUTED, wraplength=950)
        self.observed_period.pack(anchor="w", pady=(0, 4))
        self.graph.bind("<Configure>", lambda e: self.plot())
        self.graph.bind("<Motion>", self.inspect_graph)
        self.graph.bind("<Leave>", lambda e: self.graph_title.configure(text="Свободное место на томе"))
        self.change_label = self.navigation(hist, "change")
        self.history_map = ttk.Button(self.change_label.master, text="Показать на карте", command=self.show_history_map)
        self.history_map.pack(side="right")
        self.change_nav_layout = flow(self.change_label.master, self.change_label.master.winfo_children())
        self.change_rows = table(hist, [("Папка", 340), ("Было", 110), ("Стало", 110), ("Изменение", 120)])
        self.change_rows.bind("<Double-1>", self.enter_change)
        storage = ttk.Frame(hist, style="Surface.TFrame", padding=(10, 7))
        storage.pack(fill="x", pady=(8, 0))
        title = ttk.Label(storage, text="Хранилище истории   ·   Сбалансированный профиль",
                          style="Surface.TLabel", foreground=INK, font=("Segoe UI", 10, "bold"))
        title.pack(anchor="w")
        self.usage_label = ttk.Label(storage, style="Surface.TLabel")
        self.usage_label.pack(anchor="w")
        ttk.Style(window).configure("History.Horizontal.TProgressbar", background=ACCENT, troughcolor=BG,
                                    lightcolor=ACCENT, darkcolor=ACCENT, bordercolor=BG, thickness=px(window, 7))
        self.usage_bar = ttk.Progressbar(storage, style="History.Horizontal.TProgressbar")
        self.usage_bar.pack(fill="x", pady=4)
        self.usage_area = ttk.Label(storage, style="Surface.TLabel")
        self.usage_area.pack(anchor="w")
        policy = ttk.Label(storage, style="Surface.TLabel",
                           text="Если хватает места: до 6 ч все снимки, затем по часам до 48 ч и по дням до 30 суток.")
        policy.pack(anchor="w")
        def wrap_usage(event):
            for label in (title, self.usage_label, self.usage_area, policy):
                label.configure(wraplength=max(80, event.width - px(storage, 30)))
        storage.bind("<Configure>", wrap_usage)
        modes = row_frame(current)
        self.map_mode = tk.StringVar(value=MAP_MODES[0])
        self.mode_buttons = []
        for mode in MAP_MODES:
            button = ttk.Radiobutton(modes, text=mode, value=mode, variable=self.map_mode, command=self.map_page)
            button.pack(side="left", padx=(0, 12))
            self.mode_buttons.append(button)
        self.map_files = ttk.Button(modes, text="Изменения файлов в этой ветви", command=self.show_map_files)
        self.map_files.pack(side="right")
        flow(modes, self.mode_buttons + [self.map_files])
        self.map_help = ttk.Label(current, foreground=MUTED, wraplength=760)
        self.map_help.pack(anchor="w")
        self.map_label = self.navigation(current, "map")
        self.canvas = tk.Canvas(current, height=215, background="white", highlightthickness=0)
        self.canvas.pack(fill="x", pady=4)
        self.canvas.bind("<Configure>", lambda e: self.paint_map())
        self.tile_paths = {}
        self.canvas.bind("<Button-1>", self.click_map)
        self.map_rows = table(current, [("Папка", 360), ("На диске", 125)])
        self.map_rows.bind("<Double-1>", self.enter_map)
        ttk.Label(big, text="До 200 файлов по занятому месту, от большего к меньшему. Назначение определено по пути.",
                  foreground=MUTED, wraplength=760).pack(anchor="w", pady=(0, 8))
        self.big_rows = table(big, [("Имя файла", 250), ("Назначение", 165), ("На диске", 100), ("Длина", 100), ("Путь", 195)])
        self.big_path = path_details(big, self.big_rows)
        self.changed_tab = changed
        changes_bar = row_frame(changed)
        self.file_scope_label = ttk.Label(changes_bar)
        self.file_scope_label.pack(side="left")
        ttk.Button(changes_bar, text="Весь выбранный диск / каталог", command=self.clear_file_scope).pack(side="right")
        self.scope_layout = flow(changes_bar, changes_bar.winfo_children())
        self.files_hint = ttk.Label(changed, foreground=MUTED, wraplength=760)
        self.files_hint.pack(anchor="w", pady=(0, 8))
        self.file_changes = table(changed, [("Имя файла", 220), ("Было", 95), ("Стало", 95), ("Изменение", 155), ("Путь", 210)])
        self.diff_path = path_details(changed, self.file_changes)
        ttk.Label(review, text="Подборка для ручного разбора. В последней колонке указано, почему файл попал в список.",
                  foreground=MUTED, wraplength=760).pack(anchor="w", pady=(0, 8))
        self.review_rows = table(review, [("Путь от выбранной папки", 360), ("На диске", 105), ("Основание для проверки", 275)])
        self.coverage_summary = ttk.Label(coverage, font=("Segoe UI", 12, "bold"))
        self.coverage_summary.pack(anchor="w")
        ttk.Label(coverage, text="Пропуск ветви затрагивает её подпапки. При ошибке файла из сравнения исключается сумма файлов непосредственно в его папке.",
                  foreground=MUTED, wraplength=760).pack(anchor="w", pady=(4, 6))
        filters = row_frame(coverage)
        ttk.Label(filters, text="Показать").pack(side="left", padx=(0, 8))
        self.skip_filter = tk.StringVar(value="Все причины")
        selector = ttk.Combobox(filters, state="readonly", textvariable=self.skip_filter,
                                values=("Все причины","Нет доступа","Исключено из обхода","Ссылка или смена пути","Ошибка чтения"))
        selector.pack(side="left")
        selector.bind("<<ComboboxSelected>>", lambda e: self.coverage_page())
        self.hole_rows = table(coverage, [("Путь", 250), ("Область", 115), ("Причина", 295), ("Случаев", 80)])
        self.status = ttk.Label(page, foreground=MUTED)
        self.status.pack(anchor="w")
        self.period_settings = ("Сегодня", "", "")
        def rewrap(event):
            if event.widget is page:
                width = max(100, event.width - px(page,65))
                for label in (self.indicator,self.metric,self.graph_title,self.observed_period,self.detail,self.map_help,self.files_hint,self.status,self.file_scope_label,self.coverage_summary):
                    label.configure(wraplength=width)
                self.map_label.configure(wraplength=max(80,width-px(page,110)))
                self.change_label.configure(wraplength=max(80,width-px(page,110)))
                for tab_frame in (big, review, coverage):
                    for child in tab_frame.winfo_children():
                        if isinstance(child,ttk.Label):
                            child.configure(wraplength=width)
        page.bind("<Configure>", rewrap)
        self.source_changed()
        self.win.bind("<F1>", lambda event: self.help_button.invoke())
        self.win.bind("<F5>", lambda e: self.capture() if not self.closing else None)
        self.win.bind("<F8>", lambda e: self.watch() if not self.closing and not self.watch_button.instate(["disabled"]) else None)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        def cancel_timers(event):
            if event.widget is window:
                for timer in (self.tick_timer, self.button_timer):
                    if timer is not None:
                        window.after_cancel(timer)
        window.bind("<Destroy>", cancel_timers, add="+")
        self.tick()

    def navigation(self, parent, name):
        bar = row_frame(parent)
        ttk.Button(bar, text="↑ Выше", width=8, command=lambda: self.move(name, None)).pack(side="left")
        label = ttk.Label(bar, font=("Segoe UI", 10, "bold"), wraplength=520)
        label.pack(side="left", padx=8)
        return label

    def section_changed(self, event=None):
        i = self.tabs.index("current")
        self.compact_nav.current(i)
        self.page_title.configure(text=self.sections[i] if self.wide else "WasteWatcher")
        for index, button in enumerate(self.nav_buttons):
            button.configure(bg="#174786" if index == i else NAV,
                             fg="white" if index == i else NAV_TEXT)

    def open_storage(self):
        try:
            os.startfile(checked_root(self.db.directory), "explore")
        except (OSError, ValueError) as exc:
            messagebox.showerror("Папка истории", str(exc), parent=self.win)

    def storage_settings(self):
        if self.scan_job or self.closing:
            messagebox.showinfo("Хранилище", "Дождитесь завершения замера или отмените его.", parent=self.win)
            return
        if monitor_running(self.db.directory) or (self.starting_monitor is not None and self.starting_monitor.poll() is None):
            messagebox.showinfo("Хранилище", "Дождитесь запуска фонового наблюдения и остановите его.", parent=self.win)
            return
        if os.name != "nt" and observer_fresh(self.db.monitor_state(), time.time()):
            messagebox.showinfo("Хранилище", f"Текущая папка: {self.db.directory}\n\nДля смены хранилища сначала остановите фон.", parent=self.win)
            return
        from .storage_dialog import select_history
        chosen = select_history(self.win, current=self.db.directory)
        if chosen is not None and chosen.directory != self.db.directory:
            self.next_history = chosen
            self.close()

    def show_usage(self, total, area="", percent=0):
        self.usage_label.configure(text=total)
        self.usage_area.configure(text=area)
        self.usage_bar.configure(value=percent)

    def source_changed(self):
        self.show_usage("Чтение хранилища…")
        self.source_label.configure(text=f"Область наблюдения   {self.root}")
        self.arrange_controls()
        self.map_path = self.change_path = "."
        self.file_scope = "."
        self.indicator.configure(text="Проверка фонового наблюдения…")
        self.login.set(self.registration(self.root) == "selected")
        self.invalidate()

    def choose(self):
        path = filedialog.askdirectory(initialdir=str(self.root), title="Выберите диск или папку", mustexist=True)
        if path:
            try:
                root = checked_root(path)
                if root.is_relative_to(self.db.directory):
                    raise ValueError("Выбран каталог данных программы.")
                self.root = root
                self.source_changed()
            except (OSError, ValueError) as exc:
                messagebox.showerror("Выбор папки", str(exc), parent=self.win)

    def period_changed(self, event=None):
        if self.period.get() == "Свой период":
            self.dates.pack(after=self.periodbar, fill="x")
        else:
            self.dates.pack_forget()
        self.apply_dates()

    def apply_dates(self):
        try:
            bounds(self.period.get(), self.start.get(), self.end.get())
        except ValueError:
            messagebox.showerror("Период", "Введите даты в формате ГГГГ-ММ-ДД. Для точного времени добавьте ЧЧ:ММ.")
            return
        self.period_settings = self.period.get(), self.start.get(), self.end.get()
        self.invalidate()

    def invalidate(self):
        self.revision += 1
        self.cache_key = None
        self.chart_key = None
        self.usage_at = 0
        self.refresh_at = 0

    def capture(self):
        if self.scan_job:
            self.stop.set()
            return
        self.stop.clear()
        dest = self.root
        def capture_in_worker():
            self.db.capture(dest, self.stop.is_set,
                            lambda n, d: self.events.put(f"Прочитано файлов: {n:,} · папок: {d:,}"))
        self.scan_job = self.jobs.submit(capture_in_worker)
        self.measure.configure(text="Отменить замер")
        self.arrange_controls()
        self.source.configure(state="disabled")
        self.status.configure(text="Сканирование…")

    def watch(self):
        try:
            requested = signal_monitor(self.db.directory)
            if requested:
                self.indicator.configure(text="Наблюдение останавливается")
            elif os.name == "nt" and monitor_running(self.db.directory):
                raise OSError("Не удалось остановить фоновый процесс. Повторите попытку.")
            elif os.name != "nt" and observer_fresh(self.db.monitor_state(), time.time()):
                self.db.stop_monitor()
            else:
                if self.starting_monitor is not None and self.starting_monitor.poll() is None:
                    return
                self.starting_monitor = start_background(self.root, self.db.directory)
            self.refresh_at = 0
            self.watch_button.configure(state="disabled")
            self.button_timer = self.win.after(1500, lambda: self.watch_button.configure(state="normal"))
        except (OSError, ValueError, sqlite3.Error) as exc:
            messagebox.showerror("Фоновое наблюдение", str(exc))

    def registration(self, root):
        if os.name != "nt":
            return "off"
        try:
            value = startup_value()
            if value in startup_commands(root, self.startup_directory):
                return "selected"
            return "other" if value else "off"
        except (OSError, ValueError) as exc:
            log_failure("startup_registration", exc)
            return "unknown"

    def toggle_login(self):
        try:
            set_startup(self.root, self.login.get(), self.startup_directory)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Автозапуск", str(exc))
        self.login.set(self.registration(self.root) == "selected")
        self.invalidate()

    def request(self):
        at = time.time()
        first, end = bounds(*self.period_settings, at=at)
        period = self.period_settings[0]
        boot = first if period == "С запуска Windows" else None
        root, revision, previous, chart_key = self.root, self.revision, self.cache_key, self.chart_key
        usage_due = time.monotonic() >= self.usage_at
        def read():
            registration = self.registration(root)
            try:
                state = self.db.monitor_state()
            except (sqlite3.Error, OSError, ValueError) as exc:
                log_failure("observer_state", exc)
                state = None
            try:
                return read_history(state, registration)
            except OSError as exc:
                log_failure("refresh_volume", exc)
                message = "Не удалось прочитать выбранную область или хранилище. Проверьте подключение и доступ."
            except (sqlite3.Error, ValueError) as exc:
                log_failure("refresh_history", exc)
                message = "Не удалось прочитать историю. Программа повторит попытку."
            update = (None, None, {}, {}, {}, {}, {}, {}, [])
            chart = ([], set(), message)
            usage = ("Статистика хранилища временно недоступна",)
            return revision, None, None, chart, update, state, usage, (registration, None, None, message)

        def read_history(state, registration):
            self.db.maintain()
            volume = str(root.stat().st_dev)
            index, earlier = comparison_index(self.db, root, volume, period, first, end)
            interval = (first, end)
            if period == LAST_TWO:
                interval = (index[0][1], index[-1][1]) if index else None
            edges = self.db.timeline_edges(root, volume, *interval) if interval else ()
            chart = None
            if edges != chart_key:
                points = self.db.timeline(root, volume, *interval) if interval else []
                gaps, summary = observation_summary(points, boot)
                chart = (chart_points(points), gaps, summary)
            def load_snapshot(entry):
                snap = self.db.load(entry[0])
                # Another writer can prune the row between index and load. A
                # reused SQLite identifier must never borrow another area's data.
                if (snap.finished != entry[1] or snap.volume != volume
                        or os.path.normcase(snap.root) != os.path.normcase(str(root))):
                    raise ValueError("Снимок изменился во время чтения.")
                return snap

            key = (index[0], index[-1], earlier) if index else ()
            update = None
            if key != previous:
                latest = load_snapshot(index[-1]) if index else None
                earliest = load_snapshot(index[0]) if len(index) > 1 else None
                coverage = LinkCoverage()
                changes, direct, movement = folder_changes(earliest, latest, coverage=coverage) if earliest else ({},{},{})
                sizes = subtree_sizes(latest) if latest else {}
                baseline = (earliest.finished, earliest.free, link_notice(coverage), earlier) if earliest else None
                files = file_differences(earliest, latest) if earliest else []
                # Tk needs the index and displayed details, not 100k+ per-directory stat lists.
                display = replace(latest, folders={}, recent=[], single_index=None, hard_links=[]) if latest else None
                update = (display, baseline, sizes, child_index(sizes), changes, direct, movement, child_index(movement), files)
            # Other areas can change the total without changing this period's endpoints.
            usage = None
            if usage_due or update is not None:
                try:
                    usage = history_usage_summary(self.db.usage(root, volume))
                except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
                    log_failure("history_usage", exc)
                    usage = ("Статистика хранилища временно недоступна",)
            # Successful observations are independent of the displayed period. These
            # timestamps include manual scans; neither implies the background started.
            now_edges = self.db.timeline_edges(root, volume, 0, at)
            latest_sample = now_edges[-1][0] if now_edges[-1] else None
            latest_index = self.db.index(root, volume, 0, at, last_two=True)
            latest_snapshot = latest_index[-1][1] if latest_index else None
            return revision, key, edges, chart, update, state, usage, (registration, latest_sample, latest_snapshot, None)
        self.fetch_job = self.jobs.submit(read)

    def accept(self, payload):
        revision, key, edges, chart, update, state, usage, observation = payload
        if revision != self.revision:
            return
        registration, latest_sample, latest_snapshot, read_error = observation
        exit_code = self.starting_monitor.poll() if self.starting_monitor is not None else 0
        starting = exit_code is None
        start_failed = exit_code not in (0, None)
        selected = state is not None and os.path.normcase(state[0]) == os.path.normcase(str(self.root))
        windows = os.name == "nt"
        active, indicator = observation_status(
            windows=windows, running=windows and monitor_running(self.db.directory),
            state=state, selected=selected, registration=registration, at=time.time(), starting=starting,
            latest_sample=latest_sample, latest_snapshot=latest_snapshot, read_error=read_error)
        if start_failed and not active:
            indicator += "\nНе удалось запустить фон. Проверьте папку истории и журнал запуска (F1)."
        if active:
            self.starting_monitor = None
        if windows:
            self.login.set(registration == "selected")
        self.watch_button.configure(text="Остановить фон" if active else "Наблюдать в фоне")
        self.arrange_controls()
        self.indicator.configure(text=indicator)
        if chart is not None:
            self.chart_key = edges
            self.samples, self.gaps, summary = chart
            self.observed_period.configure(text=summary)
            self.plot()
        if usage is not None:
            self.show_usage(*usage)
            self.usage_at = time.monotonic() + 60
        if update is None:
            return
        self.cache_key = key
        (latest, first, self.sizes, self.folder_children, self.changes, self.direct,
         self.movement, self.change_children, self.file_rows) = update
        self.has_pair = first is not None
        self.history_map.configure(state="normal" if self.movement else "disabled")
        for button in self.mode_buttons[1:]:
            button.configure(state="normal" if first else "disabled")
        if not first:
            self.map_mode.set(MAP_MODES[0])
        self.snapshot = latest
        self.metric.configure(text="Нет снимков за этот период")
        self.detail.configure(text="Сделайте снимок или включите наблюдение. Для сравнения нужны два снимка.")
        if latest:
            self.metric.configure(text=f"Свободно на момент снимка   {size(latest.free)}")
            self.detail.configure(text=f"Первый замер в периоде · {stamp(latest.finished)}. Следующий снимок позволит сравнить папки.")
        if not first and self.period_settings[0] == LAST_HOUR:
            detail = f"Один снимок в {stamp(latest.finished)}." if latest else "За час нет завершённых снимков."
            self.detail.configure(text=f"{detail} Для сравнения за более длинный интервал выберите «{LAST_TWO}».")
        if first:
            change = first[1] - latest.free
            explained = sum(new - old for old, new in self.direct.values())
            self.metric.configure(text=f"Изменение занятого места на томе   {signed(change)}")
            self.detail.configure(text=comparison_note(first[0], latest.finished, first[3]) + "\n"
                                  f"В сопоставимых папках {signed(explained)}   ·   "
                                  f"Остальная разница по тому {signed(change - explained)}"
                                  + ("\n" + first[2] if first[2] else ""))
        if read_error:
            self.metric.configure(text="Снимки временно недоступны")
            self.detail.configure(text=read_error)
        self.map_page()
        self.change_page()
        self.big_path.set("")
        fill(self.big_rows, ((Path(path).name, file_kind(latest.root, path), size(actual), size(logical), str(self.root / path))
                             for actual, path, logical in (latest.largest if latest else [])))
        self.files_page()
        fill(self.review_rows, ((path, size(actual), reason) for actual, path, logical, reason in (latest.candidates if latest else [])
                                if file_kind(latest.root, path) not in {"Компонент Windows","Компонент программы","Исполняемый файл"}))
        self.coverage_page()
        if not self.scan_job and latest:
            self.status.configure(text=f"Снимок {stamp(latest.finished)} · мест с пропусками: {len(latest.holes)} · размеры указаны на диске")
        elif not self.scan_job:
            self.status.configure(text="")

    def tick(self):
        try:
            while not self.events.empty():
                self.status.configure(text=self.events.get())
            if self.scan_job and self.scan_job.done():
                job, self.scan_job = self.scan_job, None
                self.measure.configure(text="Сделать снимок")
                self.arrange_controls()
                self.source.configure(state="normal")
                try:
                    job.result()
                    self.invalidate()
                except Cancelled:
                    self.status.configure(text="Замер отменён. Предыдущая история доступна.")
                except Busy as exc:
                    self.status.configure(text=str(exc))
                except Exception as exc:
                    log_failure("manual_scan", exc)
                    self.status.configure(text="Ошибка замера: " + str(exc))
            if self.closing:
                if not self.scan_job:
                    self.jobs.shutdown(wait=False, cancel_futures=True)
                    self.win.destroy()
                    return
            if self.fetch_job and self.fetch_job.done():
                job, self.fetch_job = self.fetch_job, None
                self.accept(job.result())
            if not self.fetch_job and time.monotonic() >= self.refresh_at and not self.closing:
                self.refresh_at = time.monotonic() + 5
                self.request()
        except Exception as exc:
            self.show_usage("Статистика хранилища временно недоступна")
            self.usage_at = 0
            self.status.configure(text=f"Ошибка чтения истории: {exc}")
            self.refresh_at = time.monotonic() + 5
            log_failure("refresh", exc)
        self.tick_timer = self.win.after(250, self.tick)

    def inspect_graph(self, event):
        if not self.samples:
            return
        first, last = self.samples[0][0], self.samples[-1][0]
        left, right = self.axis
        fraction = (event.x-left) / max(1, right-left)
        target = first + (last-first) * min(1, max(0, fraction))
        i = bisect_left(self.samples, (target, -1))
        at, value = min(self.samples[max(0, i-1):i+1], key=lambda p: abs(target-p[0]))
        self.graph_title.configure(text=f"Свободное место на томе · {stamp(at)} · {size(value)}")

    def plot(self):
        c = self.graph
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if w < 100:
            return
        if not self.samples:
            c.create_text(w / 2, h / 2, text="Здесь появится график свободного места", fill=MUTED)
            return
        vals = [value for _, value in self.samples]
        lo, hi = min(vals), max(vals)
        first, last = self.samples[0][0], self.samples[-1][0]
        high_label, low_label = size(hi), size(lo)
        if hi != lo and high_label == low_label:
            low_label = f"−{size(hi-lo)} от макс."
        left = max(self.chart_font.measure(s) for s in (high_label,low_label)) + px(c,18)
        right, top, bottom = w - px(c,16), px(c,18), h - px(c,28)
        self.axis = (left,right)
        for y, label in [(top, high_label), (bottom, low_label)]:
            c.create_text(left - px(c,8), y, text=label, anchor="e", fill=MUTED)
            c.create_line(left, y, right, y, fill="#d9e4f2")
        segments = []
        for at, val in self.samples:
            x = left + (at-first)/(last-first)*(right-left) if last != first else left
            y = bottom - (val - lo) / (hi - lo) * (bottom - top) if hi != lo else (bottom + top) / 2
            if not segments or at in self.gaps:
                segments.append([])
            segments[-1].append((x,y))
        for line in segments:
            if len(line) > 1:
                c.create_polygon((line[0][0],bottom), *line, (line[-1][0],bottom), fill="#d4e6fc", outline="")
                c.create_line(*line, fill=ACCENT, width=px(c,2))
            x,y = line[-1]
            radius = px(c,3)
            c.create_oval(x-radius,y-radius,x+radius,y+radius,fill=ACCENT,outline="")
        labels = [datetime.fromtimestamp(t).strftime("%H:%M:%S") if last-first < 60 else stamp(t) for t in (first,last)]
        c.create_text(left, h - px(c,11), text=labels[0], anchor="w", fill=MUTED)
        if labels[0] != labels[1] and right-left > sum(self.chart_font.measure(label) for label in labels):
            c.create_text(right, h - px(c,11), text=labels[1], anchor="e", fill=MUTED)

    def move(self, kind, path):
        current = self.map_path if kind == "map" else self.change_path
        if path is None:
            path = current.rsplit("/", 1)[0] if "/" in current else "."
        if kind == "map":
            self.map_path = path
            self.map_page()
        else:
            self.change_path = path
            self.change_page()

    def show_map_files(self):
        self.file_scope = self.map_path
        self.files_page()
        self.tabs.select(self.changed_tab)

    def show_history_map(self):
        path = self.change_path
        selected = self.change_rows.selection()
        if selected:
            index = self.change_rows.offset + self.change_rows.index(selected[0])
            if index < len(self.changed_items):
                path = self.changed_items[index][0]
        gain, loss = self.movement.get(path, (0,0))
        self.map_mode.set(MAP_MODES[1 if gain >= loss else 2])
        self.move("map", path)
        self.tabs.select(1)

    def clear_file_scope(self):
        self.file_scope = "."
        self.files_page()

    def files_page(self):
        self.file_scope_label.configure(text="Ветвь · " + self.file_scope)
        self.scope_layout()
        self.diff_path.set("")
        prefix = self.file_scope + "/"
        rows = []
        for path, a, b in self.file_rows:
            if self.file_scope != "." and not path.startswith(prefix):
                continue
            label = signed(b-a) if a is not None and b is not None else ("Есть только в конце" if a is None else "Есть только в начале")
            rows.append((Path(path).name, size(a) if a is not None else "—", size(b) if b is not None else "—",
                         label, str(self.root / path)))
        fill(self.file_changes, rows)
        if not self.has_pair:
            hint = "Для сравнения нужны два снимка в выбранном периоде."
        elif not rows:
            hint = "В сохранённой выборке этой ветви изменений файлов не обнаружено. Сумма папки учитывает и остальные доступные файлы."
        else:
            hint = "Разница известна для путей с двумя размерами. Прочерк означает, что путь отсутствовал в выборке этого снимка."
        self.files_hint.configure(text=hint)

    def coverage_page(self):
        holes = self.snapshot.holes if self.snapshot else {}
        rows, locations = [], set()
        for path, reasons in holes.items():
            for key, count in reasons.items():
                scope, reason = key.split(":", 1)
                if self.skip_filter.get() in ("Все причины", skip_group(reason)):
                    locations.add(path)
                    rows.append((path, "Вся ветвь" if scope == "tree" else "Файлы папки", reason, count))
        fill(self.hole_rows, rows)
        summary = f"Последний снимок периода   ·   путей с пропусками: {len(locations)} из {len(holes)}   ·   случаев: {sum(r[-1] for r in rows)}"
        self.coverage_summary.configure(text=summary if self.snapshot else "За выбранный период нет снимка")

    def map_page(self):
        mode = self.map_mode.get()
        delta = mode != MAP_MODES[0]
        if self.map_path not in (self.movement if delta else self.sizes):
            self.map_path = "."
        if delta:
            side = 0 if mode == MAP_MODES[1] else 1
            items = [(p, self.movement[p][side]) for p in self.change_children.get(self.map_path, ())]
            total = self.movement.get(self.map_path, (0, 0))[side]
            a,b = self.direct.get(self.map_path, (0,0))
            self.map_direct = max(0, b-a if side == 0 else a-b)
            help_text = f"Площадь показывает {mode.lower()} в сопоставимых папках за период. Щёлкните ветвь для детализации."
        else:
            items = [(p, self.sizes[p]) for p in self.folder_children.get(self.map_path, ())]
            total = self.sizes.get(self.map_path, 0)
            self.map_direct = total - sum(value for _, value in items)
            help_text = "Площадь показывает занятое место в последнем снимке. Щёлкните прямоугольник, чтобы раскрыть папку."
        if not self.has_pair:
            help_text += " Для отображения изменений нужны два снимка в выбранном периоде."
        self.map_help.configure(text=help_text)
        self.map_files.configure(state="normal" if self.has_pair else "disabled")
        self.map_label.configure(text=f"{self.root if self.map_path == '.' else self.map_path}   ·   {size(total)}")
        self.map_rows.heading("1", text=mode)
        self.map_items = sorted(((p,v) for p,v in items if v or not delta), key=lambda item: (-item[1], item[0]))
        rows = [(key.rsplit("/", 1)[-1], size(val)) for key, val in self.map_items]
        if self.map_direct:
            rows.append(("Файлы непосредственно в папке", size(self.map_direct)))
        fill(self.map_rows, rows)
        self.paint_map()

    def paint_map(self):
        c = self.canvas
        c.delete("all")
        self.tile_paths.clear()
        items = [(key, val) for key, val in getattr(self, "map_items", []) if val > 0]
        shown = items[:16]
        rest = sum(val for _, val in items[16:])
        if rest:
            shown.append((None, rest))
        if getattr(self, "map_direct", 0):
            shown.append(("", self.map_direct))
        w, h = c.winfo_width(), c.winfo_height()
        if not shown:
            c.create_text(w/2, h/2, fill=MUTED, text="Нет измеренного объёма для этого режима")
        mode = self.map_mode.get()
        palette = COLORS if mode == MAP_MODES[0] else (
            ["#994b2d", "#a65932", "#884a36", "#a04c26"] if mode == MAP_MODES[1] else ["#326799", "#285887", "#254774", "#336b9f"])
        for i, ((key, value), (x,y,tw,th)) in enumerate(tiles(shown, 0, 0, w, h)):
            tag = f"tile{i}"
            self.tile_paths[tag] = key
            c.create_rectangle(x, y, x+tw, y+th, fill=palette[i % len(palette)], outline="white", width=2, tags=tag)
            space = tw - px(c,14)
            if self.chart_font.measure(size(value)) <= space and th >= 2*self.chart_font.metrics("linespace") + px(c,12):
                label = key.rsplit("/", 1)[-1] if key else ("Другие папки" if key is None else "Файлы папки")
                if self.chart_font.measure(label) > space:
                    low, high = 0, len(label)
                    while low < high:
                        mid = (low+high+1)//2
                        if self.chart_font.measure(label[:mid]+"…") <= space:
                            low = mid
                        else:
                            high = mid-1
                    label = label[:low]+"…"
                c.create_text(x+px(c,7), y+px(c,6), text=label+"\n"+size(value), fill="white", anchor="nw", tags=tag)

    def click_map(self, event):
        # Text and rectangle share a tag. One binding lasts for the entire canvas.
        for tag in self.canvas.gettags("current"):
            path = self.tile_paths.get(tag)
            if path:
                self.move("map", path)
                return
            if path == "" and self.has_pair:
                self.show_map_files()
                return

    def enter_map(self, event):
        iid = self.map_rows.identify_row(event.y)
        if iid:
            index = self.map_rows.offset + self.map_rows.index(iid)
            if index < len(self.map_items):
                self.move("map", self.map_items[index][0])
            elif self.has_pair:
                self.show_map_files()

    def change_page(self):
        if self.change_path not in self.changes:
            self.change_path = "."
        self.change_label.configure(text=f"Изменения папок   /   {self.change_path}")
        self.change_nav_layout()
        self.changed_items = sorted(((key, self.changes[key]) for key in self.change_children.get(self.change_path, ())),
                                    key=lambda item: -abs(item[1][1] - item[1][0]))
        rows = [(key.rsplit("/", 1)[-1], size(a), size(b), signed(b-a)) for key, (a,b) in self.changed_items]
        a,b = self.direct.get(self.change_path, (0,0))
        if a != b:
            rows.append(("Файлы непосредственно в папке", size(a), size(b), signed(b-a)))
        fill(self.change_rows, rows)

    def enter_change(self, event):
        iid = self.change_rows.identify_row(event.y)
        if iid:
            index = self.change_rows.offset + self.change_rows.index(iid)
            if index < len(self.changed_items):
                self.move("change", self.changed_items[index][0])
            elif self.has_pair:
                self.file_scope = self.change_path
                self.files_page()
                self.tabs.select(self.changed_tab)

    def close(self):
        self.closing = True
        self.stop.set()
        self.status.configure(text="Завершение работы…")


def launch(history, root, explicit_storage=False, verbose=False):
    while True:
        window = tk.Tk()
        app = Window(window, history, root, explicit_storage)
        window.mainloop()
        if app.next_history is None:
            return
        history, root, explicit_storage = app.next_history, app.root, False
        setup_log(history.directory, "desktop", verbose)
