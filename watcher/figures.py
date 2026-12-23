"""Native Canvas figures. The history and map keep their existing data and navigation."""
from datetime import datetime

from .appearance import ACCENT, INK, LINE, MUTED, SURFACE, TINT, px
from .views import size, stamp, tiles

MAP_MODES = ("Занято сейчас", "Прирост", "Уменьшение")
UNACCOUNTED = "Неучтённое пространство"
_REMAINDER = object()
_EXTRA = object()

# Strongest contrast for the largest folders. Colour isn't the only cue for changes.
_PALETTES = {
    MAP_MODES[0]: ("", (ACCENT, "#365670", "#28687A"), ("#A8DCD4", "#B4CDDD", "#CDE9E3")),
    MAP_MODES[1]: ("+", ("#99481D", "#754026", "#A44F26"), ("#F3CCAA", "#F8E2CD", "#E6BD9F")),
    MAP_MODES[2]: ("−", ("#235E8D", "#304D75", "#2B6680"), ("#B0D5ED", "#D1E6F3", "#BBD0E7")),
}


def _time_axis(c, font, left, right, y, first, last):
    """Place actual bounds first, then add intermediate times only where they fit."""
    def label(at):
        return datetime.fromtimestamp(at).strftime("%H:%M:%S") if last - first < 300 else stamp(at)

    start, end = label(first), label(last)
    span, gap = right - left, px(c, 14)
    if font.measure(start) > span:
        return
    c.create_text(left, y, text=start, font=font, anchor="w", fill=MUTED)
    stop = right - font.measure(end)
    cursor = left + font.measure(start) + gap
    if start == end or cursor > stop:
        return
    c.create_text(right, y, text=end, font=font, anchor="e", fill=MUTED)
    seen = {start, end}
    for i in range(1, 4):
        x = left + span * i / 4
        text = label(first + (last - first) * i / 4)
        half = font.measure(text) / 2
        if x - half >= cursor and x + half + gap <= stop and text not in seen:
            c.create_text(x, y, text=text, font=font, fill=MUTED)
            cursor = x + half + gap
            seen.add(text)


def plot(graph, samples, gaps, chart_font):
    """Return the same pixel bounds used to locate the nearest reading on hover."""
    c = graph
    c.delete("all")
    w, h = c.winfo_width(), c.winfo_height()
    if w < px(c, 100) or h < px(c, 70):
        return 0, max(1, w)
    if not samples:
        c.create_text(w/2, h/2, text="Здесь появится график свободного места",
                      width=w-px(c, 20), justify="center", font=chart_font, fill=MUTED)
        return 0, w

    first, last = samples[0][0], samples[-1][0]
    values = [value for _, value in samples]
    lo, hi = min(values), max(values)
    top = max(px(c, 14), chart_font.metrics("linespace") / 2 + px(c, 3))
    bottom = h - 2*top
    center = (top + bottom) / 2
    if len(samples) == 1:
        # A lone observation isn't a trend, nor a maximum and minimum to label twice.
        c.create_text(w/2, h/2 - top, text=size(hi), font=chart_font, anchor="s", fill=INK)
        c.create_text(w/2, h/2 + top, text=datetime.fromtimestamp(first).strftime("%H:%M:%S"),
                      font=chart_font, anchor="n", fill=MUTED)
        radius = px(c, 5)
        c.create_oval(w/2-radius, h/2-radius, w/2+radius, h/2+radius, fill=ACCENT, outline="")
        return 0, w

    levels = [(center, size(hi))]
    if hi != lo:
        high, low, middle = size(hi), size(lo), size((hi + lo) / 2)
        if high == low:
            low = f"−{size(hi - lo)} от макс."
        levels = [(top, high), (bottom, low)]
        if middle not in (high, low) and bottom - top >= 4*top:
            levels.append((center, middle))
    right = w - px(c, 14)
    left = max(chart_font.measure(text) for _, text in levels) + px(c, 20)
    if right - left < px(c, 60):
        levels = []
        left = px(c, 14)
    segments = []
    for at, value in samples:
        x = left + (at-first)/(last-first)*(right-left) if last != first else left
        y = bottom - (value-lo)/(hi-lo)*(bottom-top) if hi != lo else center
        if not segments or at in gaps:
            segments.append([])
        segments[-1].append((x, y))
    if hi != lo:
        for segment in segments:
            if len(segment) > 1:
                c.create_polygon((segment[0][0], bottom), *segment, (segment[-1][0], bottom),
                                 fill=TINT, outline="")
    for y, text in levels:
        c.create_text(left-px(c, 10), y, text=text, font=chart_font, anchor="e", fill=MUTED)
        c.create_line(left, y, right, y, fill=LINE)
    for segment in segments:
        if len(segment) > 1:
            c.create_line(*segment, fill=ACCENT, width=px(c, 2), joinstyle="round")
        x, y = segment[-1]
        radius = px(c, 4)
        c.create_oval(x-radius, y-radius, x+radius, y+radius, fill=ACCENT, outline=SURFACE)
    _time_axis(c, chart_font, left, right, h-top, first, last)
    return left, right


def _fit(text, font, width):
    if font.measure(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if font.measure(text[:mid] + "…") <= width:
            low = mid
        else:
            high = mid - 1
    return text[:low] + "…" if low else ""


def paint_map(canvas, map_items, map_direct, mode, chart_font, unaccounted=0, additional=0):
    """Keep non-folder tiles out of navigation."""
    c = canvas
    c.delete("all")
    items = [(path, value) for path, value in map_items if value > 0]
    shown = items[:16]
    if len(items) > 16:
        shown.append((None, sum(value for _, value in items[16:])))
    if map_direct > 0:
        shown.append(("", map_direct))
    if mode == MAP_MODES[0] and (unaccounted or additional):
        if unaccounted:
            shown.insert(0, (_REMAINDER, unaccounted))
        if additional:
            shown.insert(0, (_EXTRA, additional))
        shown.sort(key=lambda item: -item[1])
    w, h = c.winfo_width(), c.winfo_height()
    if not shown:
        c.create_text(w/2, h/2, fill=MUTED, text="Нет измеренного объёма для этого режима",
                      width=max(1, w-px(c, 20)), justify="center", font=chart_font)
        return {}

    if not hasattr(c, "tile_font"):
        c.tile_font = chart_font.copy()
        c.tile_font.configure(weight="bold")
    heading = c.tile_font
    title_h, value_h = heading.metrics("linespace"), chart_font.metrics("linespace")
    sign, dark, light = _PALETTES[mode]
    gutter, small, large = px(c, 3), px(c, 6), px(c, 12)
    wide, tall = px(c, 150), px(c, 70)
    paths = {}
    for i, ((key, value), (x, y, tw, th)) in enumerate(tiles(shown, 0, 0, w, h)):
        tag = f"tile{i}"
        paths[tag] = None if key in (_REMAINDER, _EXTRA) else key
        if key is _REMAINDER:
            bg, fg = "#F5D9A5", "#573911"
        elif key is _EXTRA:
            bg, fg = "#DCD7F4", "#372C68"
        elif not key:
            bg, fg = "#E1E9EB", INK
        elif i < len(dark):
            bg, fg = dark[i], SURFACE
        else:
            bg, fg = light[(i-len(dark)) % len(light)], INK
        c.create_rectangle(x, y, x+tw, y+th, fill=bg, outline=SURFACE, width=gutter, tags=tag)
        pad_x, pad_y = large if tw >= wide else small, large if th >= tall else small
        space = tw - 2*pad_x
        if th < title_h + 2*pad_y or space < heading.measure("…"):
            continue
        if key is _REMAINDER:
            name = UNACCOUNTED if heading.measure(UNACCOUNTED) <= space else "Остаток"
        elif key is _EXTRA:
            name = "Дополнительно учтено"
            if heading.measure(name) > space:
                name = "Учтено отдельно"
        else:
            name = key.rsplit("/", 1)[-1] if key else ("Другие папки" if key is None else "Файлы папки")
        label = _fit(" ".join(name.splitlines()), heading, space)
        amount = sign + size(value)
        if label:
            c.create_text(x+pad_x, y+pad_y, text=label, fill=fg, anchor="nw", font=heading, tags=tag)
        extra = th - title_h - value_h - 2*pad_y
        if chart_font.measure(amount) <= space and extra >= 0:
            c.create_text(x+pad_x, y+pad_y+title_h+min(extra, gutter), text=amount, fill=fg,
                          anchor="nw", font=chart_font, tags=tag)
    return paths
