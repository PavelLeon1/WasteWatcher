import base64
import heapq
from itertools import chain
import logging
import os
import stat
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from .platform_io import ChangedFile, ExcludedDirectory, checked_directory, file_measure, indirect_reason, space

LOG = logging.getLogger("wastewatcher")
MIB = 1024 ** 2
SHARED = "<файлы с несколькими жёсткими ссылками>"
SINGLE = struct.Struct("<QQ")  # file ID and allocation, in folder traversal order


def _encode_singles(records):
    # Group equal byte positions before the JSON body is compressed. High
    # address bytes and cluster-aligned sizes then form long repeated runs.
    width = SINGLE.size
    columns = b"".join(records[i::width] for i in range(width))
    return base64.b64encode(columns).decode("ascii")


def _decode_singles(encoded):
    columns = base64.b64decode(encoded, validate=True)
    count, remainder = divmod(len(columns), SINGLE.size)
    if remainder:
        raise ValueError("Повреждён индекс файлов снимка")
    records = bytearray(len(columns))
    for i in range(SINGLE.size):
        records[i::SINGLE.size] = columns[i*count:(i+1)*count]
    return SINGLE.iter_unpack(records)


class Cancelled(Exception):
    pass


class BackgroundPace:
    """Aim for 25% of one core during traversal. Time spent waiting for I/O counts as idle."""
    def __init__(self, stop):
        self.stop = stop
        self.wall = time.monotonic()
        self.cpu = time.thread_time()
        self.steps = 0

    def checkpoint(self):
        self.steps += 1
        if self.steps % 32:
            return
        elapsed = time.monotonic() - self.wall
        if elapsed < 0.025:
            return
        delay = 4 * (time.thread_time() - self.cpu) - elapsed
        if delay > 0 and self.stop.wait(min(0.2, delay)):
            raise Cancelled()
        self.wall = time.monotonic()
        self.cpu = time.thread_time()


@dataclass
class Snapshot:
    root: str
    volume: str
    started: float
    finished: float = 0
    free: int = 0
    # Direct logical bytes, allocated bytes, unique file count.
    folders: dict = field(default_factory=dict)
    holes: dict = field(default_factory=dict)
    largest: list = field(default_factory=list)
    candidates: list = field(default_factory=list)
    version: int = 1
    recent: list = field(default_factory=list)
    # None identifies old snapshots without file IDs. The binary index avoids
    # keeping a Python object or a path for every single-link file.
    single_index: str | None = None
    # One row per shared file: ID, allocation, then indices into folders.
    hard_links: list = field(default_factory=list)

    def data(self):
        return vars(self)


def reason_for(path, length, modified, now, parts=None):
    if parts is None:
        parts = {part.casefold() for part in path.parts[:-1]}
    if {"windows", "system32", "winsxs", "windowsapps", "program files", "program files (x86)"} & parts:
        return ""
    if parts & {"cache", ".cache", "caches", "code cache", "gpucache"}:
        return "Файл в каталоге кэша"
    if parts & {"temp", "tmp"}:
        return "Файл во временной папке"
    if path.suffix.lower() in {".msi", ".exe", ".msix"} and parts & {"downloads", "загрузки"}:
        if now - modified >= 30 * 86400:
            return "Установщик в загрузках старше 30 дней"
    if length >= 256 * MIB and path.suffix.lower() not in {".exe", ".dll", ".sys"}:
        return "Крупный файл · от 256 МиБ"
    return ""


def keep(heap, item, limit=200):
    if len(heap) < limit:
        heapq.heappush(heap, item)
    elif item > heap[0]:
        heapq.heapreplace(heap, item)


def scan(root, private_dir, cancelled=lambda: False, progress=lambda files, folders: None, pace=None):
    root, root_info = checked_directory(root)
    private_dir = Path(private_dir).absolute()
    if root.is_relative_to(private_dir):
        raise ValueError("Каталог данных WasteWatcher исключён из анализа.")
    volume = root_info.st_dev
    snap = Snapshot(str(root), str(volume), time.time())
    pending = [(root, ".")]
    seen_links = {}
    singles = bytearray()
    count = 0
    biggest, candidates, recent = [], [], []
    deadline = time.monotonic()
    log_deadline = deadline + 30

    def issue(key, scope, reason):
        kinds = snap.holes.setdefault(key, {})
        label = scope + ":" + reason
        kinds[label] = kinds.get(label, 0) + 1
        LOG.debug("skip %s %s", key, label)

    def failure(exc):
        if isinstance(exc, PermissionError):
            return "нет доступа"
        if isinstance(exc, FileNotFoundError):
            return "исчез во время обхода"
        if isinstance(exc, ChangedFile):
            return str(exc)
        return f"ошибка ОС ({getattr(exc, 'winerror', None) or exc.errno or '?'})"

    while pending:
        if pace:
            pace.checkpoint()
        if cancelled():
            raise Cancelled()
        directory, key = pending.pop()
        parts = None
        folder_index = len(snap.folders)
        totals = snap.folders.setdefault(key, [0, 0, 0])
        try:
            # Revalidate ancestors too. A queued directory may have been
            # replaced by a junction since it was first enumerated.
            try:
                _, directory_info = checked_directory(directory)
            except ExcludedDirectory as exc:
                issue(key, "tree", exc.reason)
                continue
            except ValueError:
                issue(key, "tree", "путь изменился во время обхода")
                continue
            if directory_info.st_dev != volume:
                issue(key, "tree", "другой том")
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    if pace:
                        pace.checkpoint()
                    if cancelled():
                        raise Cancelled()
                    if time.monotonic() >= deadline:
                        progress(count, len(snap.folders))
                        deadline = time.monotonic() + 0.4
                        if deadline >= log_deadline:
                            LOG.info("scan progress files=%d folders=%d pending=%d incomplete=%d",
                                     count, len(snap.folders), len(pending), len(snap.holes))
                            log_deadline = deadline + 30
                    path = Path(entry.path)
                    child = entry.name if key == "." else key + "/" + entry.name
                    if path == private_dir:
                        issue(child, "tree", "данные WasteWatcher")
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        issue(child, "tree", failure(exc))
                        issue(key, "files", failure(exc))
                        continue
                    exclusion = indirect_reason(info)
                    if exclusion:
                        if stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                            issue(child, "tree", exclusion)
                        else:
                            issue(key, "files", exclusion)
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append((path, child))
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    try:
                        logical, allocated, identity = file_measure(path, info)
                    except OSError as exc:
                        issue(key, "files", failure(exc))
                        continue
                    bucket = totals
                    file_id, links = identity or (0, 1)
                    if links > 1:
                        previous = seen_links.get(file_id)
                        if previous is not None:
                            if previous[-1] != folder_index:
                                previous.append(folder_index)
                            continue
                        seen_links[file_id] = [file_id, allocated, folder_index]
                        bucket = snap.folders.setdefault(SHARED, [0, 0, 0])
                    else:
                        singles.extend(SINGLE.pack(file_id, allocated))
                    bucket[0] += logical
                    bucket[1] += allocated
                    bucket[2] += 1
                    count += 1
                    keep(biggest, (allocated, child, logical))
                    if allocated >= MIB:
                        keep(recent, (info.st_mtime, child, allocated))
                    if parts is None:
                        parts = {part.casefold() for part in directory.parts}
                    reason = reason_for(path, logical, info.st_mtime, snap.started, parts)
                    if reason:
                        keep(candidates, (allocated, child, logical, reason))
        except OSError as exc:
            if directory == root:
                raise
            issue(key, "tree", failure(exc))
    if cancelled():
        raise Cancelled()
    _, final_info = checked_directory(root)
    if final_info.st_dev != volume:
        raise OSError("Во время сканирования сменился том")
    snap.free = space(root)
    snap.single_index = _encode_singles(singles)
    snap.hard_links = list(seen_links.values())
    snap.finished = time.time()
    snap.largest = sorted(biggest, reverse=True)
    snap.candidates = sorted(candidates, reverse=True)
    snap.recent = [(path, allocated) for _, path, allocated in sorted(recent, reverse=True)]
    progress(count, len(snap.folders))
    LOG.info("scan complete files=%d folders=%d incomplete=%d shared_files=%d duration=%.2fs",
             count, len(snap.folders), len(snap.holes), len(seen_links), snap.finished - snap.started)
    return snap


def ancestors(key):
    yield key
    while "/" in key:
        key = key.rsplit("/", 1)[0]
        yield key
    if key != ".":
        yield "."


@dataclass
class LinkCoverage:
    legacy: bool = False
    excluded_before: int = 0
    excluded_after: int = 0


def _align_links(snap, other_links):
    """Reclassify a single file as shared if it had aliases at the other end."""
    shared = {row[0]: row for row in snap.hard_links}
    moved = {}
    missing = other_links - shared.keys()
    if missing:
        # Folder counts delimit runs of ordinary files. SHARED is a synthetic
        # row and never consumes a run. JSON serialization keeps insertion order.
        records = _decode_singles(snap.single_index)
        for folder_id, path in enumerate(snap.folders):
            if path == SHARED:
                continue
            for _ in range(snap.folders[path][2]):
                record = next(records, None)
                if record is None:
                    raise ValueError("Повреждён индекс файлов снимка")
                file_id, allocated = record
                if file_id in missing:
                    shared[file_id] = [file_id, allocated, folder_id]
                    moved[path] = moved.get(path, 0) + allocated
        if next(records, None) is not None:
            raise ValueError("Лишние записи в индексе файлов снимка")

    return moved, shared


def _link_totals(snap, shared, other_links, covered):
    folders = list(snap.folders)
    total = excluded = 0
    for file_id, allocated, *parents in shared.values():
        # If both sizes were measured, losing one alias does not hide growth.
        # A one-sided observation may instead be due to a coverage gap.
        if file_id in other_links or all(covered(folders[i]) for i in parents):
            total += allocated
        else:
            excluded += allocated
    return total, excluded


def comparable_folders(before, after, *, coverage=None):
    """Compare disjoint direct allocations, dropping uncertain coverage on either side."""
    if (os.path.normcase(before.root), before.volume, before.version) != (
        os.path.normcase(after.root), after.volume, after.version
    ):
        raise ValueError("Выбраны несопоставимые снимки")
    trees, files = set(), set()
    incomplete = False
    for snap in (before, after):
        for path, reasons in snap.holes.items():
            for reason in reasons:
                (trees if reason.startswith("tree:") else files).add(path)
                if reason != "tree:данные WasteWatcher":
                    incomplete = True

    def covered(path):
        return path not in files and not any(part in trees for part in ancestors(path))

    old_moved, new_moved = {}, {}
    if SHARED in before.folders or SHARED in after.folders:
        coverage = coverage or LinkCoverage()
        if before.single_index is None or after.single_index is None:
            coverage.legacy = True
            old = before.folders.get(SHARED, (0, 0, 0))[1]
            new = after.folders.get(SHARED, (0, 0, 0))[1]
            if incomplete:
                coverage.excluded_before, coverage.excluded_after = old, new
                old = new = 0
        else:
            left = {row[0] for row in before.hard_links}
            right = {row[0] for row in after.hard_links}
            old_moved, old_links = _align_links(before, right)
            new_moved, new_links = _align_links(after, left)
            old, coverage.excluded_before = _link_totals(before, old_links, new_links, covered)
            new, coverage.excluded_after = _link_totals(after, new_links, old_links, covered)
        if old or new:
            yield SHARED, old, new, new-old
    extra = (path for path in after.folders if path not in before.folders)
    for path in chain(before.folders, extra):
        if path == SHARED or not covered(path):
            continue
        old = before.folders.get(path, (0, 0, 0))[1] - old_moved.get(path, 0)
        new = after.folders.get(path, (0, 0, 0))[1] - new_moved.get(path, 0)
        yield path, old, new, new-old


def compare(before, after, include_unchanged=False):
    rows = (row for row in comparable_folders(before, after) if row[3] or include_unchanged)
    return sorted(rows, key=lambda row: -abs(row[3]))


def subtree_sizes(snap):
    totals = {path: values[1] for path, values in snap.folders.items()}
    # A scan includes the parent of every visited directory.
    for path in sorted(totals, key=len, reverse=True):
        if path != ".":
            parent = path.rpartition("/")[0] or "."
            totals[parent] += totals[path]
    return totals
