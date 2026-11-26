import heapq
from itertools import chain
import logging
import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from .platform_io import checked_root, file_measure, indirect, space

LOG = logging.getLogger("wastewatcher")
MIB = 1024 ** 2
SHARED = "<файлы с несколькими жёсткими ссылками>"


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
    root = checked_root(root)
    private_dir = Path(private_dir).absolute()
    if root.is_relative_to(private_dir):
        raise ValueError("Каталог данных WasteWatcher исключён из анализа.")
    snap = Snapshot(str(root), str(root.stat().st_dev), time.time())
    volume = root.stat().st_dev
    pending = [(root, ".")]
    seen_links = set()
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
        return f"ошибка ОС ({getattr(exc, 'winerror', None) or exc.errno or '?'})"

    while pending:
        if pace:
            pace.checkpoint()
        if cancelled():
            raise Cancelled()
        directory, key = pending.pop()
        parts = None
        totals = snap.folders.setdefault(key, [0, 0, 0])
        try:
            # Revalidate ancestors too. A queued directory may have been
            # replaced by a junction since it was first enumerated.
            try:
                checked_root(directory)
            except ValueError:
                issue(key, "tree", "путь стал ссылкой или изменился")
                continue
            if directory.lstat().st_dev != volume:
                issue(key, "tree", "ссылка, другой том или облачный объект")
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
                    if indirect(info):
                        if stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                            issue(child, "tree", "ссылка или облачный каталог")
                        else:
                            issue(key, "files", "ссылка или облачный файл")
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
                    if identity:
                        if identity in seen_links:
                            continue
                        seen_links.add(identity)
                        bucket = snap.folders.setdefault(SHARED, [0, 0, 0])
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
    if str(checked_root(root).stat().st_dev) != snap.volume:
        raise OSError("Во время сканирования сменился том")
    snap.free = space(root)
    snap.finished = time.time()
    snap.largest = sorted(biggest, reverse=True)
    snap.candidates = sorted(candidates, reverse=True)
    snap.recent = [(path, allocated) for _, path, allocated in sorted(recent, reverse=True)]
    progress(count, len(snap.folders))
    LOG.info("scan complete files=%d folders=%d incomplete=%d duration=%.2fs",
             count, len(snap.folders), len(snap.holes), snap.finished - snap.started)
    return snap


def ancestors(key):
    yield key
    while "/" in key:
        key = key.rsplit("/", 1)[0]
        yield key
    if key != ".":
        yield "."


def comparable_folders(before, after):
    """Compare disjoint direct allocations, dropping uncertain coverage on either side."""
    if (os.path.normcase(before.root), before.volume, before.version) != (
        os.path.normcase(after.root), after.volume, after.version
    ):
        raise ValueError("Выбраны несопоставимые снимки")
    trees, files = set(), set()
    for snap in (before, after):
        for path, reasons in snap.holes.items():
            for reason in reasons:
                (trees if reason.startswith("tree:") else files).add(path)
    extra = (path for path in after.folders if path not in before.folders)
    for path in chain(before.folders, extra):
        if path in files or any(part in trees for part in ancestors(path)):
            continue
        if path == SHARED and (trees or files):
            continue
        old = before.folders.get(path, (0, 0, 0))[1]
        new = after.folders.get(path, (0, 0, 0))[1]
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
