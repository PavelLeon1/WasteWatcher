"""Desktop theme, adaptive controls and scrollable work area."""
import os
import tkinter as tk
from pathlib import Path
from tkinter import font, ttk

INK, MUTED, BG, SURFACE = "#172C37", "#516573", "#F3F6F7", "#FFFFFF"
ACCENT, TINT, LINE = "#08756E", "#E1F4F0", "#DAE3E6"
NAV, NAV_TEXT, NAV_CURRENT = "#172C37", "#D1DFE3", "#21484E"
BODY, STRONG, SMALL = ("Segoe UI", 10), ("Segoe UI", 10, "bold"), ("Segoe UI", 9)


def px(widget, value):
    return max(1, round(value * widget.winfo_fpixels("1i") / 96))


def decorate(window):
    icon = Path(__file__).resolve().parents[1] / "assets" / "wastewatcher.ico"
    if os.name == "nt" and icon.is_file():
        window.iconbitmap(default=str(icon))
    style = ttk.Style(window)
    style.theme_use("clam")
    def scale(*values):
        return tuple(px(window, value) for value in values)

    style.configure(".", font=BODY, background=BG, foreground=INK)
    style.configure("Surface.TFrame", background=SURFACE)
    style.configure("Surface.TLabel", background=SURFACE, foreground=MUTED)
    style.configure("TSeparator", background=LINE)
    # Override clam's bevels and blue active/disabled states together.
    for name, base, fg, hover, pressed, border, padding in (
        ("TButton", SURFACE, INK, "#EDF5F4", TINT, "#BBCDD0", (11, 6)),
        ("Accent.TButton", ACCENT, SURFACE, "#06635E", "#05534F", ACCENT, (11, 6)),
        ("Quiet.TButton", BG, ACCENT, TINT, "#CFEAE6", BG, (7, 3)),
    ):
        style.configure(name, background=base, foreground=fg, bordercolor=border,
                        lightcolor=base, darkcolor=base, relief="flat", padding=scale(*padding),
                        font=STRONG if name == "Accent.TButton" else BODY, focuscolor=fg)
        for option in ("background", "lightcolor", "darkcolor"):
            style.map(name, **{option: [("disabled", "#E9EEEF"), ("pressed", pressed), ("active", hover)]})
        style.map(name, foreground=[("disabled", "#637480")],
                  bordercolor=[("disabled", LINE), ("focus", ACCENT), ("active", ACCENT)])
    style.configure("Quiet.TButton", width=-1)
    for name in ("TCheckbutton", "TRadiobutton"):
        style.configure(name, padding=scale(4, 5), indicatorbackground=SURFACE)
        style.map(name, background=[("active", TINT)], foreground=[("disabled", "#667782")])
    for name in ("TCombobox", "TEntry"):
        style.configure(name, padding=scale(7, 5), bordercolor="#BBCDD0", arrowcolor=ACCENT,
                        arrowsize=px(window, 13), lightcolor=SURFACE, darkcolor=SURFACE)
        style.map(name, fieldbackground=[("readonly", SURFACE)], background=[("readonly", SURFACE)],
                  bordercolor=[("focus", ACCENT), ("active", ACCENT)])
    style.configure("Treeview.Cell", padding=(px(window, 5), 0))
    style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, borderwidth=0,
                    bordercolor=LINE, lightcolor=LINE, darkcolor=LINE,
                    rowheight=font.Font(window, font=BODY).metrics("linespace") + px(window, 13))
    style.map("Treeview", background=[("selected", "#C5EAE4")], foreground=[("selected", INK)])
    style.configure("Treeview.Heading", font=STRONG, padding=scale(7, 6), borderwidth=0,
                    background="#E1E9EB", foreground=INK, relief="flat",
                    lightcolor=LINE, darkcolor=LINE, bordercolor=LINE)
    for direction, side in (("Vertical","top"), ("Horizontal","left")):
        name = direction + ".TScrollbar"
        style.layout(name, [(direction + ".Scrollbar.trough", {"sticky":"nswe", "children":[
            (direction + ".Scrollbar.thumb", {"expand":True, "sticky":"nswe", "side":side})]})])
        style.configure(name, arrowsize=px(window,11), gripcount=0, troughcolor="#E9EEEF",
                        background="#738A93", borderwidth=0, bordercolor="#E9EEEF",
                        lightcolor="#738A93", darkcolor="#738A93", relief="flat")
        for option in ("background","lightcolor","darkcolor"):
            style.map(name, **{option:[("pressed",ACCENT), ("active",MUTED)]})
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
                              fill=("#DBFCF6", "#87E1D2", "#38BDAE")[i], outline="")
    return mark


def nav_button(rail, index, label, command):
    """Use the native, focusable button for each action; draw the small icons at display DPI."""
    row = tk.Frame(rail, bg=NAV)
    row.pack(fill="x", padx=px(rail, 10), pady=px(rail, 2))
    marker = tk.Frame(row, width=px(rail, 3), bg=NAV)
    marker.pack(side="left", fill="y")
    icon = tk.Canvas(row, width=px(rail, 20), height=px(rail, 20), bg=NAV, highlightthickness=0)
    icon.pack(side="left", padx=(px(rail, 12), px(rail, 7)))
    button = tk.Button(row, text=label, anchor="w", relief="flat", borderwidth=0, highlightthickness=1,
                       highlightcolor="#72DACF", cursor="hand2", padx=px(rail, 4), pady=px(rail, 10),
                       font=BODY, activebackground=NAV_CURRENT, activeforeground=SURFACE, command=command)
    button.pack(side="left", fill="x", expand=True)
    icon.configure(cursor="hand2")
    icon.bind("<Button-1>", lambda event: button.invoke())
    button.bind("<Return>", lambda event: button.invoke())
    width = px(rail, 1.4)
    def line(*points):
        icon.create_line(*(px(rail, p) for p in points), width=width, capstyle="round", joinstyle="round")
    if index == 0:  # clock
        icon.create_oval(*[px(rail, v) for v in (2, 2, 18, 18)], width=width)
        line(10, 5, 10, 10, 14, 12)
    elif index == 1:  # map
        line(2, 3, 18, 3, 18, 17, 2, 17, 2, 3)
        line(11, 3, 11, 17)
        line(11, 9, 18, 9)
    elif index == 2:  # file
        line(4, 2, 11, 2, 16, 7, 16, 18, 4, 18, 4, 2)
        line(11, 2, 11, 7, 16, 7)
        line(7, 12, 13, 12)
    elif index == 3:  # changes
        line(2, 6, 17, 6, 13, 2)
        line(18, 14, 3, 14, 7, 18)
    elif index == 4:  # inspect
        icon.create_oval(*[px(rail, v) for v in (2, 2, 14, 14)], width=width)
        line(13, 13, 18, 18)
    else:  # coverage
        line(10, 2, 17, 5, 17, 11, 15, 15, 10, 18, 5, 15, 3, 11, 3, 5, 10, 2)
        line(10, 6, 10, 10)
        line(10, 13, 10, 14)
    def select(current):
        bg = NAV_CURRENT if current else NAV
        fg = "#79E2D3" if current else NAV_TEXT
        row.configure(bg=bg)
        marker.configure(bg=fg if current else NAV)
        icon.configure(bg=bg)
        for item in icon.find_all():
            icon.itemconfigure(item, **{"outline" if icon.type(item) == "oval" else "fill": fg})
        button.configure(bg=bg, fg=SURFACE if current else NAV_TEXT, highlightbackground=bg)
    button.set_current = select
    select(False)
    return button


def flow(frame, widgets):
    """Wrap whole controls to another line when their requested widths no longer fit."""
    for widget in widgets:
        widget.pack_forget()
    def arrange(event=None):
        available = max(1, frame.winfo_width())
        x = y = line = 0
        rows = [[]]
        gap = px(frame, 6)
        for widget in widgets:
            width = min(available, widget.winfo_reqwidth())
            height = widget.winfo_reqheight()
            if x and x + width > available:
                rows.append([])
                x, y, line = 0, y + line + gap, 0
            rows[-1].append((widget, x, y, width, height))
            x += width + gap
            line = max(line, height)
        for row in rows:
            tallest = max(item[-1] for item in row)
            for widget, left, top, width, height in row:
                widget.place(x=left, y=top+(tallest-height)//2, width=width, height=height)
        desired = y + line
        if int(frame.cget("height")) != desired:
            frame.configure(height=desired)
    frame.bind("<Configure>", arrange, add="+")
    initial = frame.after_idle(arrange)
    frame.bind("<Destroy>", lambda event: frame.after_cancel(initial), add="+")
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
    def reveal(event):
        # Tabbing to a button or table below a short viewport must not lose focus off-screen.
        widget = event.widget
        if not bar.winfo_manager() or not str(widget).startswith(str(body) + ".") or not widget.winfo_viewable():
            return
        y = widget.winfo_rooty() - canvas.winfo_rooty()
        if y >= canvas.winfo_height() or y + widget.winfo_height() <= 0:
            top = widget.winfo_rooty() - body.winfo_rooty() - px(body, 8)
            canvas.yview_moveto(top / max(1, body.winfo_height()))
    parent.winfo_toplevel().bind("<FocusIn>", reveal, add="+")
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
        if not box or bodyfont.measure(value) + px(view, 18) <= min(box[2], view.winfo_width()-box[0]):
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
