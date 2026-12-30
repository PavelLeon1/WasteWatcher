"""Presentation helpers shared by the chart, period comparison and folder map."""
import time
from datetime import datetime, timedelta
from itertools import pairwise
from math import nextafter
from pathlib import Path, PureWindowsPath

from .accounting import UNVERIFIED
from .drops import DROP, GAP, DropWindow
from .platform_io import INDIRECT_REASONS
from .scanning import ancestors, comparable_folders

LAST_TWO = "Два последних снимка"
LAST_HOUR = "Последний час"
YESTERDAY = "Вчера"
HOUR = 3600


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
    if (reason in INDIRECT_REASONS or reason.startswith("ссылка")
            or reason in ("данные WasteWatcher", "загрузка при открытии", "другой том")):
        return "Исключено из обхода"
    if "изменил" in reason or "исчез" in reason or reason == "не каталог":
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


def volume_extras(snap, measured):
    root = Path(snap.root)
    if (not root.anchor or root != Path(root.anchor) or snap.capacity is None
            or not 0 <= snap.free <= snap.capacity or
            any(type(n) is not int or n <= 0 for n in snap.extra_allocations.values())
            or sum(snap.extra_allocations.values()) > snap.capacity - snap.free - measured):
        return {}
    return snap.extra_allocations


def balance_warning(snap):
    """Не выдаём разновременные измерения за точный баланс, в том числе в старой истории."""
    notes = []
    if snap.free_min is not None and snap.free_max is not None and snap.free_max - snap.free_min >= DROP:
        notes.append(f"За время обхода свободное место изменялось на {size(snap.free_max - snap.free_min)}. "
                     "Размеры файлов и свободное место могли относиться к разным моментам.")
    if "files:" + UNVERIFIED in snap.holes.get(".", {}):
        notes.append("Неподтверждённый размер системного файла исключён из баланса.")
    return " ".join(notes)


def volume_breakdown(snap, measured, current_capacity=None):
    """Only a whole-volume root can be compared with the volume's used bytes."""
    root = Path(snap.root)
    if not root.anchor or root != Path(root.anchor):
        return 0, ""
    estimated = snap.capacity is None
    capacity = current_capacity if estimated else snap.capacity
    if capacity is None or not 0 <= snap.free <= capacity:
        return 0, "Нет данных для расчёта занятого места на томе."
    used = capacity - snap.free
    note = " Оценка по сегодняшней ёмкости тома." if estimated else ""
    if measured > used:
        return 0, (f"Сумма папок превышает занятое место на {size(measured-used)}. "
                   "Во время обхода данные могли измениться." + note)
    extras = volume_extras(snap, measured)
    if extras:
        measured += sum(extras.values())
    elif snap.extra_allocations:
        note += " Дополнительные размеры расходятся с балансом тома и исключены."
    warning = balance_warning(snap)
    if warning:
        note += " " + warning
    share = f" ({100 * measured / used:.1f} %)" if used and not warning else ""
    return used - measured, f"Учтено {size(measured)} из {size(used)}{share}." + note


def volume_details(snap, measured, remainder, reference):
    lines = [f"Снимок от {stamp(snap.finished)}", f"Файлы в папках и общие файлы — {size(measured)}"]
    if snap.package_bytes:
        lines.append(f"    в том числе WindowsApps — {size(snap.package_bytes)}")
    extras = volume_extras(snap, measured)
    for label, amount in sorted(extras.items(), key=lambda row: -row[1]):
        lines.append(f"{label} — {size(amount)}")
    lines.append(f"Остаток — {size(remainder)}")
    if snap.diagnostic:
        report = snap.diagnostic
        lines.extend(["", f"Сводка Windows от {stamp(report['at'])} учтена в этом снимке."])
        if "shadow_used" in report:
            lines.append(f"Из выделенного для копий места использовано {size(report['shadow_used'])}.")
        lines.append(f"Расхождение счётчиков при сверке — {size(report['drift'])}.")
        return "\n".join(lines)
    if extras:
        lines.extend(["", "Для закрытых файлов использованы размеры из каталогов. "
                      "Эти данные могут отставать от изменений файлов."])
    if reference:
        date = datetime.fromtimestamp(reference["at"]).strftime("%d.%m.%Y %H:%M")
        lines.extend(["", f"Отдельный замер Windows от {date}"])
        if "shadow" in reference:
            lines.extend([f"Теневые копии — выделено {size(reference['shadow'])}, из них "
                          f"использовано {size(reference['shadow_used'])}",
                          f"Прочие данные System Volume Information — {size(reference['system'] - reference['shadow'])}"])
        else:
            lines.append(f"System Volume Information — {size(reference['system'])}")
        lines.extend([f"Системные файлы NTFS — {size(reference['ntfs'])}",
                      f"Структуры каталогов — {size(reference['directories'])}",
                      f"Дополнительные потоки и метаданные файлов — {size(reference['streams'])}",
                      "", "Размеры могли измениться. Данные разового замера "
                      "показаны для справки и не вычитаются из остатка."])
    else:
        lines.extend(["", "В остаток могут входить теневые копии, служебные данные "
                      "файловой системы и папки с ограниченным доступом."])
    return "\n".join(lines)


def snapshot_notice(before, after):
    """Describe the evidence at each boundary without assigning a confidence score."""
    notes = []
    for label, snap in (("Начало", before), ("Конец" if before else "Снимок", after)):
        if not snap:
            continue
        parts = []
        if snap.free_min is None or snap.free_max is None:
            parts.append("мало замеров для оценки колебаний")
        elif snap.free_max - snap.free_min >= DROP:
            parts.append(f"размах свободного места на томе за обход {size(snap.free_max - snap.free_min)}")
        if "files:" + UNVERIFIED in snap.holes.get(".", {}):
            parts.append(UNVERIFIED)
        if snap.holes:
            parts.append(f"путей с пропусками — {len(snap.holes)}")
        if parts:
            notes.append(f"{label} · " + ", ".join(parts) + ".")
    if before and after and (balance_warning(before) or balance_warning(after)):
        notes.append("При сравнении исключены оценки файлов подкачки и гибернации.")
    if notes:
        return "Точность ограничена. " + " ".join(notes)
    return "При обходе не выявлено пропусков или резких колебаний свободного места."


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


def duration(value, *, seconds=False):
    mins, secs = divmod(int(value), 60)
    days, rest = divmod(mins, 24 * 60)
    hours, mins = divmod(rest, 60)
    units = [(days, "дн."), (hours, "ч"), (mins, "мин")]
    if seconds:
        units.append((secs, "с"))
    return " ".join(f"{n} {unit}" for n, unit in units if n) or ("<1 с" if seconds else "<1 мин")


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
        area = (f"Снимков в области: {usage.area_count}   ·   Доступная история: {duration(usage.newest - usage.oldest)}"
                f" ({stamp(usage.oldest)} – {stamp(usage.newest)})")
    return total, area, min(100, percent)


def bounds(period, start="", end="", *, at=None):
    at = time.time() if at is None else at
    now = datetime.fromtimestamp(at)
    if period == LAST_TWO:
        # Candidate range. The history query supplies the actual boundaries.
        return 0, at
    if period == "С запуска Windows":
        from .platform_io import tick_count
        return at - tick_count() / 1000, at
    if period == "Свой период":
        start, end = start.strip(), end.strip()
        first = datetime.strptime(start, "%Y-%m-%d %H:%M" if " " in start else "%Y-%m-%d")
        if " " in end:
            last = datetime.strptime(end, "%Y-%m-%d %H:%M") + timedelta(minutes=1)
        else:
            last = datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)
        if first >= last:
            raise ValueError("Начало периода должно быть раньше его конца.")
        return first.timestamp(), nextafter(last.timestamp(), -float("inf"))
    if period == LAST_HOUR:
        return at - HOUR, at
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if period == YESTERDAY:
        return (midnight - timedelta(days=1)).timestamp(), nextafter(midnight.timestamp(), -float("inf"))
    days = {"Сегодня": 1, "7 дней": 7, "30 дней": 30}[period]
    return (midnight - timedelta(days=days - 1)).timestamp(), at


def comparison_index(history, root, volume, period, first, end):
    index = history.index(root, volume, first, end, last_two=period == LAST_TWO)
    if period != LAST_HOUR or len(index) != 1:
        return index, False
    # A recent, earlier snapshot can bridge the normal ~67-minute scan cadence,
    # but a long outage must not look like a recent comparison.
    earliest = index[-1][1] - 2 * HOUR
    if earliest < first:
        before = history.index(root, volume, earliest, nextafter(first, -float("inf")), last_two=True)
        if before:
            return [before[-1], index[-1]], True
    return index, False


def comparison_note(first, last, earlier):
    a, b = (datetime.fromtimestamp(t).astimezone() for t in (first, last))
    fmt = "%d.%m %H:%M:%S" + (" %z" if a.utcoffset() != b.utcoffset() else "")
    note = f"{a.strftime(fmt)} — {b.strftime(fmt)} ({duration(last - first, seconds=True)})"
    if earlier:
        note += ". Начальный снимок раньше границы часа: это разница за интервал между снимками, а не итог за час."
    return note


OBSERVER_NOTES = {
    "первый обход через 2 минуты после запуска": "первый обход с задержкой в 2 минуты после запуска",
    "замер отложен": "замер отложен",
    "сканирование": "идёт обход папок",
    "снимок готов": "снимок сохранён",
    "том недоступен": "том недоступен",
    "том недоступен, ожидается подключение": "том недоступен, ожидается подключение",
    "том подключён": "том снова доступен",
    "хранилище заполнено, повтор при следующем опросе": "хранилище заполнено, повтор при следующем опросе",
    "ошибка замера, повтор через 5 мин": "ошибка замера, повтор через 5 мин",
}


def observer_fresh(state, at):
    return bool(state and 0 <= at - state[1] < 30)


def observation_status(*, windows, running, state, selected, registration, at,
                       latest_sample=None, latest_snapshot=None, starting=False, read_error=False):
    fresh = observer_fresh(state, at)
    active = running if windows else fresh
    if active and not fresh:
        headline = "Фоновый процесс запущен, но нет свежего отклика из базы. Проверьте доступность хранилища."
    elif active:
        if state[2]:
            headline = "Наблюдение останавливается."
        elif len(state) > 4 and state[4]:
            headline = "Наблюдение на паузе."
        else:
            headline = f"Наблюдение · {state[0]}"
            note = state[3]
            summary = OBSERVER_NOTES.get(note)
            if not summary and note.startswith("ошибка замера ("):
                summary = "ошибка замера, запланирован повтор"
            headline += f" · {summary}." if summary else "."
    elif starting:
        headline = "Запуск фонового процесса…"
    else:
        headline = "Фоновое наблюдение не запущено."
    lines = [headline]
    if windows:
        if registration == "selected":
            line = "Автозапуск зарегистрирован для выбранной области."
            if not active and not starting:
                line += " Это не подтверждает запуск. Для проверки запустите фон вручную или см. журнал запуска (F1)."
        elif registration == "other":
            line = "Автозапуск зарегистрирован для другой папки или копии WasteWatcher."
        elif registration == "unknown":
            line = "Не удалось проверить регистрацию автозапуска."
        else:
            line = "Автозапуск не зарегистрирован."
        lines.append(line)
    if read_error:
        lines.append("Последние замер и снимок выбранной области не удалось прочитать.")
    else:
        sample = stamp(latest_sample) if latest_sample is not None else "нет"
        snapshot = stamp(latest_snapshot) if latest_snapshot is not None else "нет"
        if latest_sample is not None and active and fresh and selected and at - latest_sample > 180:
            sample += f" ({duration(at - latest_sample)} назад)"
        lines.append(f"Выбранная область · последний замер места: {sample} · последний снимок: {snapshot}.")
    return active, "\n".join(lines)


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
    drops = DropWindow()
    events = recoveries = 0
    if points:
        drops.observe(*points[0])
    for (start, before), (end, after) in pairwise(points):
        new, returned = drops.observe(end, after)
        if new:
            events += 1
        if returned:
            recoveries += 1
        if end - start > GAP:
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
    if events:
        notes.append(f"Снижений на {size(DROP).replace('.0 ', ' ')} и более за 5 минут — {events}. "
                     f"Возврат хотя бы 90 % за следующие 5 минут отмечен в {recoveries} из {events} случаев.")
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
        if bucket and (previous_x != x or at - bucket[-1][0] > GAP):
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
