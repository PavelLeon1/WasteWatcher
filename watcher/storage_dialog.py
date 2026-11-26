import sqlite3
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from .appearance import BG, MUTED, NAV, brand, decorate, px
from .storage import chosen_history, storage_path


def select_history(parent=None, current=None, problem=""):
    dialog = tk.Toplevel(parent) if parent else tk.Tk()
    dialog.title("WasteWatcher · хранилище")
    decorate(dialog)
    if parent:
        dialog.transient(parent)
    result = None
    head = tk.Frame(dialog, bg=NAV, padx=16, pady=12)
    head.pack(fill="x")
    brand(head).pack(side="left")
    tk.Label(head, text="WasteWatcher", font=("Segoe UI", 15, "bold"), foreground="white", bg=NAV).pack(side="left", padx=8)
    panel = ttk.Frame(dialog, padding=18)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text="Где хранить историю?", font=("Segoe UI", 17, "bold")).pack(anchor="w")
    note = ttk.Label(panel, text="Выберите папку на локальном диске. Внутри неё WasteWatcher создаст .wastewatcher для снимков и журналов. Можно выбрать папку с прежней историей.", foreground=MUTED, wraplength=px(dialog, 440))
    note.pack(anchor="w", pady=(5, 14))
    location = tk.StringVar(dialog, value=str(current.parent if current else Path(sys.executable).parent))
    row = ttk.Frame(panel)
    row.pack(fill="x")
    entry = ttk.Entry(row, textvariable=location)
    entry.pack(side="left", fill="x", expand=True)
    def browse():
        selected = filedialog.askdirectory(parent=dialog, initialdir=location.get(), mustexist=True)
        if selected:
            location.set(selected)
    ttk.Button(row, text="Обзор…", command=browse).pack(side="left", padx=(6,0))
    preview = ttk.Label(panel, foreground=MUTED, wraplength=px(dialog,440))
    preview.pack(anchor="w", pady=(6,0))
    def update_preview(*_):
        folder = Path(location.get().strip())
        preview.configure(text=f"Файл снимков и графика\n{storage_path(folder) / 'history.sqlite3'}" if folder.is_absolute() else "")
    location.trace_add("write", update_preview)
    update_preview()
    error = ttk.Label(panel, text=problem, foreground="#9e382b", wraplength=px(dialog,440))
    error.pack(anchor="w", pady=5)
    def accept(event=None):
        nonlocal result
        try:
            folder = Path(location.get().strip())
            if not folder.is_absolute():
                raise ValueError("Введите полный путь к существующей папке.")
            result = chosen_history(folder)
        except (OSError, ValueError, sqlite3.Error) as exc:
            error.configure(text=str(exc))
            return
        dialog.destroy()
    buttons = ttk.Frame(panel)
    buttons.pack(fill="x", pady=(5,0))
    ttk.Button(buttons, text="Использовать эту папку", style="Accent.TButton", command=accept).pack(side="right")
    ttk.Button(buttons, text="Отмена", command=dialog.destroy).pack(side="right", padx=5)
    dialog.bind("<Return>", accept)
    dialog.bind("<Escape>", lambda e: dialog.destroy())
    dialog.resizable(True, False)
    dialog.minsize(px(dialog, 400), 1)
    dialog.configure(bg=BG)
    entry.focus_set()
    entry.selection_range(0, "end")
    if parent:
        dialog.grab_set()
        parent.wait_window(dialog)
    else:
        dialog.mainloop()
    return result
