"""Read-only snapshots and opt-in diagnostic summaries for the Windows client."""
import argparse
from bisect import bisect_left, bisect_right
import heapq
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import zlib

from . import diagnostic_history, explanations, history, observer_controls, views
from .drops import DropWindow, GAP
from .platform_io import checked_root
from .scanning import Cancelled, LinkCoverage, MemoryPressure, SHARED, Snapshot, comparable_folders

VERSION = 1
LIMIT = 8


def default_directory():
    # The experimental UI follows the installed observer, not the source profile.
    folder = Path(os.environ["LOCALAPPDATA"]) / "WasteWatcher.Settings"
    if folder.exists():
        checked_root(folder)
        settings = folder / "location.json"
        history.safe_file(settings)
        if settings.exists():
            history.prepare(folder, existing=True)
            directory = Path(json.loads(settings.read_text(encoding="utf-8"))["directory"])
            if not directory.is_absolute():
                raise ValueError("Invalid history directory")
            return directory
    return history.PROJECT / "dist" / ".wastewatcher"


class ExpiredSelection(ValueError):
    """The selected snapshot is no longer available for the current area."""


def _area(db, now, drive):
    state = db.execute("SELECT target,beat,stop FROM monitor WHERE id=1").fetchone()
    active = views.observer_fresh(state, now) and not state[2]
    target = state[0] if active else history.preferences(db)[0]
    if drive is not None:
        volumes = {name: key for name, key, _ in history.extra_drives(db, target)}
        if drive not in volumes:
            raise ExpiredSelection()
        area = os.path.normcase(drive), volumes[drive]
    elif target:
        root = checked_root(target)
        area = os.path.normcase(str(root)), str(root.stat().st_dev)
    else:
        area = db.execute("SELECT target,volume FROM snaps ORDER BY at DESC,id DESC LIMIT 1").fetchone()
    return area, active


def set_pin(directory, selection, volume, pinned, drive=None):
    """Проверяем том и ключ целиком под блокировкой записи. Повтор команды безопасен."""
    if type(pinned) is not bool or not isinstance(selection, str) or not isinstance(volume, str):
        raise ValueError("Invalid pin request")
    key = int(selection.partition("@")[0])
    store = history.History(directory, existing=True, timeout=3)
    with store.connection() as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        area, _ = _area(db, time.time(), drive)
        if not area or area[1] != volume:
            raise ExpiredSelection()
        row = db.execute("""SELECT at,length(body) FROM snaps
                            WHERE id=? AND target=? AND volume=?""", (key, *area)).fetchone()
        if not row or selection != f"{key}@{row[0]!r}":
            raise ExpiredSelection()
        if pinned:
            sizes = history.pinned_sizes(db)
            if key not in sizes and sum(sizes.values()) + row[1] > history.PIN_BUDGET:
                return "limit"
            db.execute("INSERT OR IGNORE INTO snapshot_pins(id) VALUES(?)", (key,))
        else:
            db.execute("DELETE FROM snapshot_pins WHERE id=?", (key,))
    return "pinned" if pinned else "unpinned"


def _read(directory, selection, now, compare=None, drive=None):
    with observer_controls.reader(directory) as db:
        area, active = _area(db, now, drive)
        pins = history.pinned_sizes(db)
        # snap_time covers this query. The list needs no snapshot bodies.
        index = db.execute("SELECT id,at FROM snaps WHERE target=? AND volume=? "
                           "ORDER BY at DESC,id DESC", area).fetchall() if area else []
        keys = [f"{i}@{at!r}" for i, at in index]
        try:
            position = keys.index(selection) if selection is not None else 0
            start = keys.index(compare) if compare is not None else position + 1
        except ValueError as exc:
            raise ExpiredSelection() from exc
        if compare is not None and (selection is None or start <= position):
            raise ValueError("Invalid comparison order")
        if not index:
            return None
        selected = [index[position]]
        if start < len(index):
            selected.append(index[start])
        rows = [(at, db.execute("SELECT body FROM snaps WHERE id=?", (key,)).fetchone()[0])
                for key, at in selected]
        end = rows[0][0]
        since = rows[1][0] if compare is not None else end - 86400
        samples = db.execute("SELECT at,free FROM samples WHERE target=? AND volume=? "
                             "AND at BETWEEN ? AND ? ORDER BY at", (*area, since, end)).fetchall()
    # Release the SQLite read lock before decompressing and comparing snapshots.
    snaps = []
    for at, body in rows:
        snap = Snapshot(**json.loads(zlib.decompress(body)))
        if (os.path.normcase(snap.root), snap.volume, snap.finished) != (*area, at):
            raise ValueError("Snapshot mismatch")
        snaps.append(snap)
    choices = [{"key": key, "at": at, "number": row_id, "pinned": row_id in pins}
               for key, (row_id, at) in zip(keys, index)]
    return snaps, choices, position, samples, active


def _movements(before, after, measured):
    coverage = LinkCoverage()
    breakdown = explanations.Breakdown(after.root)
    grown = shrunk = 0
    biggest = []
    for key, old, new, delta in comparable_folders(before, after, coverage=coverage):
        if delta:
            breakdown.add(key, delta)
        if delta < 0:
            shrunk -= delta
        elif delta > 0:
            grown += delta
            heapq.heappush(biggest, (delta, key, old, new))
            if len(biggest) > LIMIT:
                heapq.heappop(biggest)
    items = []
    for delta, key, old, new in sorted(biggest, reverse=True):
        label = {".": "Файлы в корне", SHARED: "Общие файлы"}.get(key, key.rsplit("/", 1)[-1])
        items.append(dict(name=label, path=key, before=old, after=new, bytes=delta))
    rest = grown - sum(item["bytes"] for item in items)
    if rest:
        items.append(dict(name="Другие папки", path="", before=None, after=None, bytes=rest))
    change = before.free - after.free
    if before.capacity is not None and after.capacity is not None:
        change += after.capacity - before.capacity
    return dict(start=before.finished, scanStart=after.started, change=change, grown=grown, shrunk=shrunk,
                breakdown=breakdown.summary(before, after, change, measured),
                residual=change - (grown - shrunk), items=items, links=views.link_notice(coverage))


def _timeline(samples, choices):
    drops = DropWindow()
    events = []
    for at, free in samples:
        new, returned = drops.observe(at, free)
        if new:
            events.append([new, None, None])
        if returned:
            events[-1][1] = at
            events[-1][2] = min(returned.loss, free - returned.low)
    # Время окончания снимков идёт по убыванию. Подбираем границы по индексу,
    # без распаковки снимков. Минимум может наступить позже пересечения порога.
    times = [-item["at"] for item in choices]
    losses = []
    for drop, recovered, returned_bytes in reversed(events):
        left = bisect_left(times, -drop.start)
        right = bisect_right(times, -drop.minimum_at) - 1
        losses.append(dict(
            start=drop.start, detected=drop.detected, minimumAt=drop.minimum_at,
            freeBefore=drop.before, freeLow=drop.low, bytes=drop.loss, recovered=recovered,
            returnedBytes=returned_bytes,
            beforeKey=choices[left]["key"] if left < len(times) else None,
            afterKey=choices[right]["key"] if right >= 0 else None))
    gaps = {b for (a, _), (b, _) in zip(samples, samples[1:]) if b - a > GAP}
    points = [dict(at=at, free=free, gap=at in gaps)
              for at, free in views.chart_points(samples, width=400)]
    return dict(points=points, losses=losses, gaps=len(gaps))


def _coverage(snap, measured, extras, reference):
    # WindowsApps входит в measured, справочный замер не участвует в балансе.
    report = snap.diagnostic or reference
    windows = None
    if report:
        windows = dict(at=report["at"], included=bool(snap.diagnostic),
                       system=report.get("system"), ntfs=report.get("ntfs"),
                       directories=report.get("directories"), streams=report.get("streams"),
                       shadow=report.get("shadow"), shadowUsed=report.get("shadow_used"),
                       drift=report.get("drift"))
    return dict(measured=measured, windowsApps=snap.package_bytes, skipped=len(snap.holes),
                excluded=bool(snap.extra_allocations and not extras), warning=views.balance_warning(snap),
                extras=[dict(name=name, bytes=size) for name, size in
                        sorted(extras.items(), key=lambda row: -row[1])],
                windows=windows)


def dashboard(directory, selection=None, *, compare=None, now=None, drive=None):
    raw = _read(directory, selection, time.time() if now is None else now, compare, drive)
    if raw is None:
        return None
    snaps, choices, position, samples, active = raw
    latest, *previous = snaps
    before = previous[0] if previous else None
    measured = sum(bucket[1] for bucket in latest.folders.values())
    remainder, summary = views.volume_breakdown(latest, measured)
    target = Path(latest.root)
    is_volume = bool(target.anchor and target == Path(target.anchor))
    extra = views.volume_extras(latest, measured)
    reference = history.read_volume_reference(directory, latest) if is_volume else None
    valid_balance = latest.capacity is not None and 0 <= latest.free <= latest.capacity - measured
    comparison = _movements(before, latest, measured) if before else None
    drive = target.drive[:1].upper()
    reports = diagnostic_history.read(directory, drive, latest.volume) if is_volume else []
    try:
        can_trace = is_volume and os.name == "nt" and str(checked_root(target).stat().st_dev) == latest.volume
    except (OSError, ValueError):
        can_trace = False
    return dict(
        area=target.name or target.drive or latest.root, isVolume=is_volume,
        volume=latest.volume, canTrace=can_trace, reports=reports,
        active=active, choices=choices, position=position, at=latest.finished, compareKey=compare,
        capacity=latest.capacity, free=latest.free, accounted=measured + sum(extra.values()),
        remainder=remainder, summary=summary, quality=views.snapshot_notice(before, latest),
        extended=bool(latest.diagnostic),
        coverage=_coverage(latest, measured, extra, reference),
        details=views.volume_details(latest, measured, remainder, reference) if is_volume and valid_balance else "",
        comparison=comparison, **_timeline(samples, choices[position:]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--snapshot")
    parser.add_argument("--compare")
    parser.add_argument("--drive")
    parser.add_argument("--pin", choices=("on", "off"))
    parser.add_argument("--volume")
    parser.add_argument("--save-diagnostic", action="store_true")
    parser.add_argument("--observer", action="store_true")
    args = parser.parse_args()
    start = time.perf_counter()
    try:
        directory = args.directory or default_directory()
        if args.pin:
            result = set_pin(directory, args.snapshot, args.volume, args.pin == "on", args.drive)
            print(json.dumps(dict(version=VERSION, pin=result, pinBudget=history.PIN_BUDGET)))
            return 0
        if args.observer:
            raw = sys.stdin.buffer.readline(65537)
            if len(raw) > 65536 or not raw.endswith(b"\n"):
                raise ValueError("Invalid request")
            result = observer_controls.request(directory, json.loads(raw), args.directory is not None)
            print(json.dumps(dict(version=VERSION, observer=result), allow_nan=False))
            return 0
        if args.save_diagnostic:
            raw = sys.stdin.buffer.read(65537)
            if len(raw) > 65536:
                raise ValueError("Report too large")
            request = json.loads(raw)
            reports = diagnostic_history.save(directory, request["report"], request["volume"])
            print(json.dumps(dict(version=VERSION, reports=reports), allow_nan=False))
            return 0
        data = dashboard(directory, args.snapshot, compare=args.compare, drive=args.drive)
    except MemoryPressure:
        return 6
    except Cancelled:
        return 4
    except history.Busy:
        return 5
    except ExpiredSelection:
        print("history_error=ExpiredSelection", file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error, ValueError, zlib.error, KeyError, TypeError, IndexError,
            OverflowError, history.Busy, RecursionError) as exc:
        # Never pass a database path or a raw exception to the presentation layer.
        print(f"history_error={type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(dict(version=VERSION, data=data), ensure_ascii=True, allow_nan=False))
    print(f"read_ms={(time.perf_counter()-start)*1000:.0f}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
