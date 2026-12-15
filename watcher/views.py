"""Presentation helpers shared by the chart, period comparison and folder map."""
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import PureWindowsPath

from .scanning import ancestors, comparable_folders

LAST_TWO = "Два последних снимка"


def file_kind(root, path):
    full = PureWindowsPath(root) / path
    parts = [p.casefold() for p in full.parts[1:]]
    dirs = set(parts[:-1])
    if parts and parts[0] == "windows":
        return "Компонент Windows"
    if parts and parts[0] in {"program files", "program files (x86)"}:
        return "Компонент программы"
    if dirs & {"cache", "caches", ".cache", "gpucache", "code cache"}:
        return "Кэш приложения"
    if full.suffix.casefold() in {".exe", ".msi", ".msix"} and dirs & {"downloads", "загрузки", "temp", "tmp"}:
        return "Возможный установщик"
    if dirs & {"temp", "tmp"}:
        return "Временная папка"
    if full.suffix.casefold() in {".exe", ".dll"}:
        return "Исполняемый файл"
    if "appdata" in dirs or ".codex" in dirs:
        return "Данные приложения"
    return "Файл пользователя" if parts and parts[0] == "users" else "Назначение неизвестно"


def skip_group(reason):
    if reason == "нет доступа":
        return "Нет доступа"
    if reason.startswith("ссылка") or reason in ("данные WasteWatcher", "загрузка при открытии"):
        return "Исключено из обхода"
    if "изменил" in reason or "исчез" in reason:
        return "Ссылка или смена пути"
    return "Ошибка чтения"


def file_differences(before, after):
    def known(snap):
        sizes = dict(snap.recent)
        sizes.update((path, actual) for actual, path, _ in snap.largest)
        return sizes
    old, new = known(before), known(after)
    changes = []
    for path in old.keys() | new.keys():
        a, b = old.get(path), new.get(path)
        if a != b:
            changes.append((path, a, b))
    def order(row):
        path, a, b = row
        known = a is not None and b is not None
        return (not known, -abs(b-a) if known else -max(a or 0, b or 0), path)
    return sorted(changes, key=order)


def child_index(paths):
    index = {}
    for path in paths:
        if path != ".":
            parent = path.rpartition("/")[0] or "."
            index.setdefault(parent, []).append(path)
    return index


def folder_changes(before, after, *, coverage=None):
    rows = list(comparable_folders(before, after, coverage=coverage))
    direct = {p: (a, b) for p, a, b, d in rows if d}
    # Only branches with a measured change need before/after navigation.
    movement = {}
    for path, (a, b) in direct.items():
        for part in ancestors(path):
            pair = movement.setdefault(part, [0, 0])
            pair[0 if b > a else 1] += abs(b-a)
    totals = {key: [0, 0] for key in movement}
    for path, a, b, _ in rows:
        if a or b:
            for part in ancestors(path):
                if part in totals:
                    totals[part][0] += a
                    totals[part][1] += b
    return totals, direct, movement


def size(value):
    if value < 0:
        return "−" + size(-value)
    for unit in ("Б", "КиБ", "МиБ", "ГиБ"):
        if value < 1024:
            return f"{value:.1f} {unit}" if unit != "Б" else f"{value:.0f} Б"
        value /= 1024
    return f"{value:.1f} ТиБ"


def signed(value):
    return ("+" if value > 0 else "") + size(value)


def link_notice(coverage):
    notes = []
    if coverage.legacy:
        notes.append("В старом снимке нет идентификаторов файлов. Смена числа ссылок может исказить сравнение.")
    if coverage.excluded_before or coverage.excluded_after:
        notes.append(f"Вне сравнения из-за пропусков у файлов с жёсткими ссылками — "
                     f"{size(coverage.excluded_before)} в начале и {size(coverage.excluded_after)} в конце.")
    return " ".join(notes)


def stamp(value):
    return datetime.fromtimestamp(value).strftime("%d.%m %H:%M")


def history_usage_summary(usage):
    """Global compressed bytes, but only the selected area's actual time span."""
    percent = 100 * usage.used_bytes / usage.budget_bytes
    label = f"{percent:.0f} %"
    if 0 < percent < 1:
        label = "<1 %"
    elif 99 < percent < 100:
        label = ">99 %"
    used = size(usage.used_bytes).replace(".0 ", " ")
    budget = size(usage.budget_bytes).replace(".0 ", " ")
    total = f"Занято {used} из {budget} ({label})   ·   Снимков всего: {usage.snapshot_count}"
    area = "В выбранной области пока нет снимков"
    if usage.area_count == 1:
        area = f"В выбранной области один снимок: {stamp(usage.oldest)}"
    elif usage.area_count > 1:
        minutes = int((usage.newest - usage.oldest) // 60)
        days, rest = divmod(minutes, 24 * 60)
        hours, mins = divmod(rest, 60)
        length = " ".join(f"{n} {unit}" for n, unit in ((days, "дн."), (hours, "ч"), (mins, "мин")) if n)
        area = (f"Снимков в области: {usage.area_count}   ·   Доступная история: {length or '<1 мин'}"
                f" ({stamp(usage.oldest)} – {stamp(usage.newest)})")
    return total, area, min(100, percent)


def bounds(period, start="", end=""):
    now = datetime.now()
    if period == LAST_TWO:
        # Candidate range. The history query supplies the actual boundaries.
        return 0, now.timestamp()
    if period == "С запуска Windows":
        from .platform_io import tick_count
        end = now.timestamp()
        return end - tick_count() / 1000, end
    if period == "Свой период":
        start, end = start.strip(), end.strip()
        first = datetime.strptime(start, "%Y-%m-%d %H:%M" if " " in start else "%Y-%m-%d")
        if " " in end:
            last = datetime.strptime(end, "%Y-%m-%d %H:%M") + timedelta(minutes=1)
        else:
            last = datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)
        if first >= last:
            raise ValueError("Начало периода должно быть раньше его конца.")
        return first.timestamp(), last.timestamp() - 0.000001
    if period == "Последний час":
        return (now - timedelta(hours=1)).timestamp(), now.timestamp()
    days = {"Сегодня": 1, "7 дней": 7, "30 дней": 30}[period]
    return (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp(), now.timestamp()


def change_tree(rows):
    result = {}
    direct = {}
    for path, old, new, delta in rows:
        direct[path] = (old, new)
        for branch in ancestors(path):
            sums = result.setdefault(branch, [0, 0])
            sums[0] += old
            sums[1] += new
    return result, direct


def children(totals, parent):
    prefix = "" if parent == "." else parent + "/"
    for path, value in totals.items():
        tail = path.removeprefix(prefix)
        if path != "." and path.startswith(prefix) and tail and "/" not in tail:
            yield path, value


def observation_summary(points, boot=None):
    notes = [f"Запуск Windows около {stamp(boot)}."] if boot is not None else []
    if points:
        notes.append(f"Доступные замеры с {stamp(points[0][0])} по {stamp(points[-1][0])}.")
    else:
        notes.append("В этом периоде нет замеров свободного места.")
    gaps = set()
    largest_drop = 0
    interval = None
    gap_loss = 0
    gap_interval = None
    for (start, before), (end, after) in pairwise(points):
        if end - start > 180:
            gaps.add(end)
            if before - after > gap_loss:
                gap_loss = before - after
                gap_interval = start, end
        elif end > start and before - after > largest_drop:
            largest_drop = before - after
            interval = start, end
    if interval:
        first, last = (datetime.fromtimestamp(t).strftime("%d.%m %H:%M:%S") for t in interval)
        notes.append(f"Наибольшее снижение между замерами с интервалом до 3 минут — {size(largest_drop)} ({first} — {last}).")
    if gap_interval:
        notes.append(f"За перерыв с {stamp(gap_interval[0])} по {stamp(gap_interval[1])} свободного места "
                     f"стало меньше на {size(gap_loss)}. Точное время изменения неизвестно.")
    elif gaps:
        notes.append("На графике есть перерывы наблюдения больше трёх минут.")
    return gaps, " ".join(notes)


def chart_points(points, width=720):
    """Keep extrema per horizontal bucket and both sides of observation gaps."""
    if len(points) <= width * 3:
        return points
    left, end = points[0][0], points[-1][0]
    scale = width / max(1, end - left)
    bucket = []
    previous_x = None
    result = []
    for at, value in points:
        x = int((at - left) * scale)
        if bucket and (previous_x != x or at - bucket[-1][0] > 180):
            result.extend(sorted({bucket[0], bucket[-1], min(bucket, key=lambda p: p[1]), max(bucket, key=lambda p: p[1])}))
            bucket = []
        previous_x = x
        bucket.append((at, value))
    if bucket:
        result.extend(sorted({bucket[0], bucket[-1], min(bucket, key=lambda p: p[1]), max(bucket, key=lambda p: p[1])}))
    return result


def tiles(items, x, y, w, h):
    """Split near equal total weight, along the longer side."""
    if not items or w <= 0 or h <= 0:
        return
    if len(items) == 1:
        yield items[0], (x, y, w, h)
        return
    total = sum(value for _, value in items)
    midpoint = 1
    prefix = items[0][1]
    while midpoint < len(items) - 1 and abs(total / 2 - prefix - items[midpoint][1]) < abs(total / 2 - prefix):
        prefix += items[midpoint][1]
        midpoint += 1
    ratio = prefix / total
    if w >= h:
        a = (x, y, w * ratio, h)
        b = (x + w * ratio, y, w * (1 - ratio), h)
    else:
        a = (x, y, w, h * ratio)
        b = (x, y + h * ratio, w, h * (1 - ratio))
    yield from tiles(items[:midpoint], *a)
    yield from tiles(items[midpoint:], *b)
