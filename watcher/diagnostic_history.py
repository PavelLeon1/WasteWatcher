"""Ограниченная история добровольных сеансов ETW. База снимков остаётся только для чтения."""
from contextlib import closing
from datetime import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unicodedata

from . import history
from .platform_io import checked_root

FILE = "disk-diagnostics.json"
LIMIT = 16
MAX_BYTES = 128 * 1024


def _number(value, maximum=2**63 - 1):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("Invalid counter")
    return value


def _candidate(name, growth):
    if (not isinstance(name, str) or not name.strip() or len(name) > 128
            or any(c in '/\\:' or unicodedata.category(c).startswith("C") for c in name)):
        raise ValueError("Invalid process name")
    return dict(name=name, growth=_number(growth))


def _validate(row):
    drive, volume = row["drive"], row["volume"]
    if (not isinstance(drive, str) or len(drive) != 1 or drive not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            or not isinstance(volume, str) or not volume.isascii() or not volume.isdecimal()
            or len(volume) > 20):
        raise ValueError("Invalid volume")
    start, low = row["start"], row["low"]
    if (any(type(x) not in (float, int) for x in (start, low))
            or not 0 < start <= low < 253402214400 or low - start > 300):
        raise ValueError("Invalid time range")
    drop = _number(row["drop"])
    candidates = row["candidates"]
    if not isinstance(candidates, list) or len(candidates) > 8:
        raise ValueError("Invalid candidate list")
    return dict(drive=drive, volume=volume, start=start, low=low, drop=drop,
                recovered=_number(row["recovered"], drop), lost=_number(row["lost"]),
                skipped=_number(row["skipped"]), missed=_number(row["missed"]),
                candidates=[_candidate(c["name"], c["growth"]) for c in candidates])


def _rows(path):
    history.safe_file(path)
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return []
    if len(raw) > MAX_BYTES:
        raise ValueError("History too large")
    doc = json.loads(raw)
    if doc["version"] != 1 or not isinstance(doc["items"], list) or len(doc["items"]) > LIMIT:
        raise ValueError("Invalid diagnostic history")
    return [_validate(row) for row in doc["items"]]


def read(directory, drive, volume):
    try:
        return [r for r in _rows(directory / FILE) if (r["drive"], r["volume"]) == (drive, volume)]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        # Повреждённая сводка не должна блокировать просмотр снимков.
        return None


def project(report, volume):
    if report["version"] != 1 or type(report["cancelled"]) is not bool:
        raise ValueError("Invalid report")
    started = datetime.fromisoformat(report["startedUtc"])
    elapsed = report["elapsedSeconds"]
    if (started.tzinfo is None or type(elapsed) not in (int, float)
            or not 0 <= elapsed <= 14500 or not math.isfinite(elapsed)):
        raise ValueError("Invalid session")
    at = started.timestamp()
    end = _number(report["to"], int(elapsed))
    begin = _number(report["from"], end)
    if not isinstance(report["candidates"], list) or len(report["candidates"]) > 8:
        raise ValueError("Invalid candidates")
    candidates = []
    for item in report["candidates"]:
        process = item["process"]
        if _number(process["pid"]) > 4 and _number(process["started"]) > 0:
            candidates.append(_candidate(process["image"], item["growth"]))
    return _validate(dict(drive=report["drive"], volume=volume, start=at + begin, low=at + end,
                          drop=report["biggestDrop"], recovered=report["recovered"],
                          lost=report["lost"], skipped=report["skipped"], missed=report["missed"],
                          candidates=candidates))


def save(directory, report, volume):
    row = project(report, volume)
    root = checked_root(Path(row["drive"] + ":\\"))
    if str(root.stat().st_dev) != volume or not time.time() - 15000 <= row["low"] <= time.time() + 5:
        raise ValueError("Stale volume or session")
    directory = checked_root(directory)
    history.prepare(directory, existing=True)
    # За время сбора настройка расположения могла измениться.
    uri = (directory / "history.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if (db.execute("PRAGMA application_id").fetchone()[0] != history.APP_ID
                or not db.execute("SELECT 1 FROM snaps WHERE target=? AND volume=? LIMIT 1",
                                  (os.path.normcase(str(root)), volume)).fetchone()):
            raise ValueError("Unrelated history")
    path = directory / FILE
    with history.exclusive(directory / "disk-diagnostics.lock"):
        rows = [row, *_rows(path)][:LIMIT]
        data = json.dumps(dict(version=1, items=rows), ensure_ascii=False, allow_nan=False).encode()
        if len(data) > MAX_BYTES:
            raise ValueError("History too large")
        stream = tempfile.NamedTemporaryFile(dir=directory, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            history.safe_file(path)
            os.replace(temp, path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    return [r for r in rows if (r["drive"], r["volume"]) == (row["drive"], volume)]
