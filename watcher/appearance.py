"""Desktop theme, adaptive controls and scrollable work area."""
import os
import tkinter as tk
from pathlib import Path
from tkinter import font, ttk

INK, MUTED, BG, ACCENT = "#132844", "#435c7c", "#edf3fb", "#2159a5"
NAV, NAV_TEXT = "#254c81", "#eaf3ff"


def gradient(parent):
    canvas = tk.Canvas(parent, bg="#122745", highlightthickness=0, borderwidth=0, width=1, height=1)
    def paint(event):
        canvas.delete("gradient")
        for i in range(128):
            color = "#%02x%02x%02x" % tuple(round(a + (b-a)*i/127) for a,b in
                                             zip((148,187,232), (13,32,65)))
            canvas.create_rectangle(0, event.height*i//128, event.width, event.height*(i+1)//128,
                                    fill=color, outline="", tags="gradient")
    canvas.bind("<Configure>", paint)
    return canvas


def px(widget, value):
    return max(1, round(value * widget.winfo_fpixels("1i") / 96))


def decorate(window):
    icon = Path(__file__).resolve().parents[1] / "assets" / "wastewatcher.ico"
    if os.name == "nt" and icon.is_file():
        window.iconbitmap(default=str(icon))
    style = ttk.Style(window)
    style.theme_use("clam")
    body = ("Segoe UI", 10)
    style.configure(".", font=body, background=BG, foreground=INK)
    style.configure("TButton", background="white", bordercolor="#c3d1e3", lightcolor="white",
                    darkcolor="white", relief="flat", padding=(10, 5))
    style.map("TButton", background=[("active", "#dceaff")])
    style.configure("Accent.TButton", background=ACCENT, foreground="white", bordercolor=ACCENT,
                    lightcolor=ACCENT, darkcolor=ACCENT, font=("Segoe UI", 10, "bold"))
    style.map("Accent.TButton", background=[("active", "#163e7c")], foreground=[("disabled", "#dce7fa")])
    style.configure("Treeview", background="white", fieldbackground="white", borderwidth=0,
                    rowheight=font.Font(window, font=body).metrics("linespace") + px(window, 12))
    style.configure("Surface.TFrame", background="white")
    style.configure("Surface.TLabel", background="white", foreground=MUTED)
    style.configure("Quiet.TButton", foreground=ACCENT, background="white", padding=(8, 4))
    style.configure("TCombobox", arrowsize=px(window,12), padding=(6,3), bordercolor="#c8d5e7",
                    arrowcolor=ACCENT, lightcolor="white", darkcolor="white")
    style.map("TCombobox", fieldbackground=[("readonly","white")], background=[("readonly","white")])
    for direction, side in (("Vertical","top"), ("Horizontal","left")):
        name = direction + ".TScrollbar"
        style.layout(name, [(direction + ".Scrollbar.trough", {"sticky":"nswe", "children":[
            (direction + ".Scrollbar.thumb", {"expand":True, "sticky":"nswe", "side":side})]})])
        style.configure(name, arrowsize=px(window,11), gripcount=0, troughcolor="#e6edf7",
                        background="#9baec9", borderwidth=0, bordercolor="#e6edf7",
                        lightcolor="#9baec9", darkcolor="#9baec9", relief="flat")
        for option in ("background","lightcolor","darkcolor"):
            style.map(name, **{option:[("pressed",ACCENT), ("active","#6986ad")]})
    style.map("Treeview", background=[("selected", "#c4ddff")], foreground=[("selected", INK)])
    style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), padding=(8, 6),
                    background="#dce7f6", foreground=INK, relief="flat")
    style.configure("TNotebook", borderwidth=0, tabmargins=0)
    style.layout("Pages.TNotebook.Tab", [])
    style.configure("Pages.TNotebook", tabmargins=0, borderwidth=0, bordercolor=BG, lightcolor=BG, darkcolor=BG)
    window.configure(background=BG)


def brand(parent):
    side = px(parent, 32)
    mark = tk.Canvas(parent, width=side, height=side, bg=NAV, highlightthickness=0)
    for i, height in enumerate((9, 16, 23)):
        x = px(parent, 3 + i * 9)
        mark.create_rectangle(x, px(parent, 27-height), x+px(parent, 6), px(parent, 27),
                              fill=("#edf6ff", "#a9d3ff", "#74b2ff")[i], outline="")
    return mark


def flow(frame, widgets):
    """Wrap whole controls to another line when their requested widths no longer fit."""
    for widget in widgets:
        widget.pack_forget()
    def arrange(event=None):
        available = max(1, frame.winfo_width())
        x = y = line = 0
        gap = px(frame, 6)
        for widget in widgets:
            width = min(available, widget.winfo_reqwidth())
            height = widget.winfo_reqheight()
            if x and x + width > available:
                x, y, line = 0, y + line + gap, 0
            widget.place(x=x, y=y, width=width, height=height)
            x += width + gap
            line = max(line, height)
        desired = y + line
        if int(frame.cget("height")) != desired:
            frame.configure(height=desired)
    frame.bind("<Configure>", arrange, add="+")
    frame.after_idle(arrange)
    return arrange


def scroll_page(parent):
    """Keep controls reachable on short screens and give tables spare height."""
    shell = ttk.Frame(parent)
    shell.pack(fill="both", expand=True)
    canvas = tk.Canvas(shell, bg=BG, borderwidth=0, highlightthickness=0)
    canvas.pack(side="left", fill="both", expand=True)
    bar = ttk.Scrollbar(shell, command=canvas.yview)
    canvas.configure(yscrollcommand=bar.set)
    body = ttk.Frame(canvas)
    item = canvas.create_window(0, 0, anchor="nw", window=body)
    geometry = None
    timer = None
    def layout(event=None):
        nonlocal geometry, timer
        timer = None
        w, h = canvas.winfo_width(), canvas.winfo_height()
        needed = max(h, body.winfo_reqheight())
        if geometry == (w,h,needed):
            return
        geometry = (w,h,needed)
        canvas.itemconfigure(item, width=w, height=0 if needed > h else h)
        canvas.configure(scrollregion=(0, 0, w, needed))
        if needed > h and not bar.winfo_manager():
            bar.pack(side="right", fill="y")
        elif needed <= h and bar.winfo_manager():
            bar.pack_forget()
    def child_resized(event):
        nonlocal timer
        relevant = event.widget in (canvas,body) or (isinstance(event.widget,ttk.Frame) and str(event.widget).startswith(str(body)+"."))
        if timer is None and relevant:
            timer = canvas.after_idle(layout)
    parent.winfo_toplevel().bind("<Configure>", child_resized, add="+")
    def dispose(event):
        if timer is not None:
            canvas.after_cancel(timer)
    canvas.bind("<Destroy>", dispose)
    def wheel(event):
        if bar.winfo_manager() and not isinstance(event.widget, (ttk.Treeview, ttk.Combobox)):
            canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
    parent.winfo_toplevel().bind("<MouseWheel>", wheel, add="+")
    return body


def show_full_cells(view):
    """Show a clipped table value on hover. F2 opens the complete selectable row."""
    bodyfont = font.Font(view, font=ttk.Style(view).lookup("Treeview", "font"))
    cell = timer = popup = None
    def clear(event=None):
        nonlocal cell, timer, popup
        if timer is not None:
            view.after_cancel(timer)
            timer = None
        if popup is not None:
            popup.destroy()
            popup = None
        cell = None
    def hover(event):
        nonlocal timer, cell
        row, column = view.identify_row(event.y), view.identify_column(event.x)
        if cell == (row,column):
            return
        clear()
        if not row or not column or column == "#0":
            return
        cell = row,column
        box = view.bbox(row,column)
        value = view.set(row,column)
        if not box or bodyfont.measure(value)+8 <= min(box[2], view.winfo_width()-box[0]):
            return
        def show():
            nonlocal timer, popup
            timer = None
            if not view.winfo_viewable() or not view.exists(row):
                return
            popup = tk.Toplevel(view)
            popup.withdraw()
            popup.overrideredirect(True)
            text = value if len(value) < 450 else value[:450]+"…  (F2)"
            tk.Label(popup, text=text, bg=NAV, fg="white", justify="left", padx=8, pady=5,
                     wraplength=px(view,400)).pack()
            popup.update_idletasks()
            x = max(0,min(event.x_root+8, view.winfo_screenwidth()-popup.winfo_reqwidth()))
            y = max(0,min(event.y_root+18, view.winfo_screenheight()-popup.winfo_reqheight()))
            popup.geometry(f"+{x}+{y}")
            popup.deiconify()
        timer = view.after(500, show)
    view.bind("<Motion>",hover,add="+")
    for sequence in ("<Leave>", "<ButtonPress>", "<MouseWheel>", "<Unmap>", "<Destroy>"):
        view.bind(sequence,clear,add="+")
