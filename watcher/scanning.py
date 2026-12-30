import base64
from contextlib import contextmanager
import heapq
from itertools import chain
import logging
import os
import stat
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import accounting, resources, usn
from .platform_io import (ChangedFile, ExcludedDirectory, check_directory_chain, checked_directory,
                          file_measure, indirect_reason, load_sample, space, volume_space)

LOG = logging.getLogger("wastewatcher")
MIB = 1024 ** 2
SHARED = "<файлы с несколькими жёсткими ссылками>"
APP_ROOT = "program files/windowsapps"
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


class MemoryPressure(Cancelled):
    """Неполный обход нельзя публиковать или продолжать после долгой паузы."""


def require_memory(stage):
    sample = resources.memory_sample()
    if resources.critical(sample):
        LOG.info("scan interrupted stage=%s available_mib=%d", stage, sample[0] // MIB)
        raise MemoryPressure()


def _cpu_budget(previous, current, cores):
    """Доля одного логического ядра. При неполных данных сохраняем исходный темп."""
    if previous is None or current is None:
        return 0.25
    idle, total = current[0] - previous[0], current[1] - previous[1]
    if total <= 0 or not 0 <= idle <= total or idle <= total * 0.30:
        return 0.25
    limit = 0.75 if current[2] else 0.55
    if idle < total * 0.55:
        limit = 0.40
    return max(0.25, min(limit, cores * 0.10))


class BackgroundPace:
    """Ожидание ввода-вывода уже входит в паузу. Нагрузка проверяется раз в секунду."""
    def __init__(self, stop, speed="adaptive"):
        self.stop = stop
        self.speed = speed
        self.wall = time.monotonic()
        self.cpu = time.thread_time()
        self.steps = 0
        self.waited = 0.0
        self.budget = 0.25
        self.cores = getattr(os, "process_cpu_count", os.cpu_count)() or 1
        self.sample = load_sample(maximum_on_ac=speed == "auto")
        self.power = self._power(self.sample)
        if speed == "auto" and self.sample and self.sample[2]:
            self.budget = 1.0
        self.next_sample = self.wall + 1
        self.slow = self.medium = self.fast = 0
        self.overloaded = False
        self.busy_samples = self.cool_samples = self.limited_samples = 0
        self.peak_load = 0
        self.resources = None

    @contextmanager
    def observe(self):
        self.resources = resources.Resources()
        with self.resources.observe():
            if self.resources.critical:
                LOG.info("scan interrupted stage=start available_mib=%d", self.resources.minimum)
                raise MemoryPressure()
            if self.resources.low:
                self.budget = 0.20
            yield

    def _update_budget(self, sample):
        previous = self.sample
        self.sample = sample
        if self._power(sample) != self.power:
            self.power = "mixed"

        # Учитываем занятость всех процессоров, включая сам обход. Разовые пики
        # не замедляют его. Разные пороги не дают скорости прыгать каждую секунду.
        load = None
        if previous is not None and sample is not None:
            idle = sample[0] - previous[0]
            total = sample[1] - previous[1]
            if total > 0 and 0 <= idle <= total:
                load = 100 * (total - idle) / total
                self.peak_load = max(self.peak_load, round(load))
        self.busy_samples = self.busy_samples + 1 if load is not None and load >= 85 else 0
        self.cool_samples = self.cool_samples + 1 if load is not None and load <= 70 else 0
        if self.busy_samples >= 3:
            self.overloaded = True
        elif self.cool_samples >= 5:
            self.overloaded = False

        if self.overloaded:
            self.budget = 0.20
            self.limited_samples += 1
        elif self.speed == "auto" and sample and sample[2]:
            self.budget = 1.0
        elif self.speed == "quiet" or (self.speed == "auto" and previous and previous[2]):
            self.budget = 0.25
        else:
            self.budget = _cpu_budget(previous, sample, self.cores)
        if self.resources is not None:
            self.resources.sample(load)
            if self.resources.critical:
                LOG.info("scan interrupted stage=walk available_mib=%d", self.resources.minimum)
                raise MemoryPressure()
            if self.resources.low:
                self.budget = min(self.budget, 0.20)

    @staticmethod
    def _power(sample):
        if sample is None:
            return "limited"
        return "mains" if sample[2] else "battery"

    def checkpoint(self):
        self.steps += 1
        if self.steps % 32:
            return
        now = time.monotonic()
        elapsed = now - self.wall
        if elapsed < 0.025:
            return
        if now >= self.next_sample:
            self._update_budget(load_sample(maximum_on_ac=self.speed == "auto"))
            self.next_sample = now + 1
            if self.budget <= 0.25:
                self.slow += 1
            elif self.budget <= 0.55:
                self.medium += 1
            else:
                self.fast += 1
        delay = (time.thread_time() - self.cpu) / self.budget - elapsed
        if self.budget < 1 and delay > 0:
            start = time.perf_counter()
            if self.stop.wait(min(0.2, delay)):
                raise Cancelled()
            self.waited += time.perf_counter() - start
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
    capacity: int | None = None
    free_min: int | None = None
    free_max: int | None = None
    # Whole-volume evidence only. Never enters the per-folder change index.
    extra_allocations: dict = field(default_factory=dict)
    package_bytes: int = 0  # Subset of folders, including links seen only in registered packages.
    diagnostic: dict = field(default_factory=dict)

    def data(self):
        return vars(self)


def _folder_rules(directory):
    """Общая причина для всей папки либо проверка отдельных файлов по размеру и возрасту."""
    parts = {part.casefold() for part in directory.parts}
    if not parts.isdisjoint({"windows", "system32", "winsxs", "windowsapps", "program files", "program files (x86)"}):
        return "", False
    if not parts.isdisjoint({"cache", ".cache", "caches", "code cache", "gpucache"}):
        return "Файл в каталоге кэша", False
    if not parts.isdisjoint({"temp", "tmp"}):
        return "Файл во временной папке", False
    return None, not parts.isdisjoint({"downloads", "загрузки"})


def _file_reason(name, length, modified, now, rules):
    reason, downloads = rules
    if reason is not None:
        return reason
    old_download = downloads and now - modified >= 30 * 86400
    if not old_download and length < 256 * MIB:
        return ""
    suffix = Path(name).suffix.lower()
    if old_download and suffix in {".msi", ".exe", ".msix"}:
        return "Установщик в загрузках старше 30 дней"
    if length >= 256 * MIB and suffix not in {".exe", ".dll", ".sys"}:
        return "Крупный файл · от 256 МиБ"
    return ""


def keep(heap, item, limit=200):
    if len(heap) < limit:
        heapq.heappush(heap, item)
    elif item > heap[0]:
        heapq.heapreplace(heap, item)


def scan(root, private_dir, cancelled=lambda: False, progress=lambda files, folders: None, pace=None,
         *, journal=None, counters=None):
    root, root_info = checked_directory(root)
    private_dir = Path(private_dir).absolute()
    if root.is_relative_to(private_dir):
        raise ValueError("Каталог данных WasteWatcher исключён из анализа.")
    volume = root_info.st_dev
    if journal and (volume, root_info.st_ino) != journal.identity:
        raise usn.InvalidJournal("volume_changed")
    snap = Snapshot(str(root), str(volume), time.time())
    low = high = space(root)
    # Share immutable parent paths among siblings. Never cache lstat results.
    pending = [(root, ".", tuple(reversed(root.parents)))]
    private_parent = private_dir.parent
    validation_s = listing_s = measure_s = 0.0
    checked_parts = measured = 0
    started = time.perf_counter()
    seen_links = {}
    whole_drive = os.name == "nt" and root == Path(root.anchor)
    closed_files = {}
    root_files = {}
    package_folders = set()
    extra_s = 0.0
    singles = bytearray()
    count = 0
    biggest, candidates, recent = [], [], []
    deadline = time.monotonic()
    log_deadline = deadline + 30
    space_interval = 5 if whole_drive else 60
    space_deadline = deadline + space_interval

    def issue(key, scope, reason):
        nonlocal buffer
        buffer = None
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

    def verification_checkpoint():
        if pace:
            pace.checkpoint()
        if cancelled():
            raise Cancelled()

    def checked_info():
        nonlocal checked_parts, validation_s
        stage = time.perf_counter()
        try:
            info = check_directory_chain(chain, volume_scan=whole_drive)
            checked_parts += len(chain)
            if info.st_dev == volume:
                return info
            issue(key, "tree", "другой том")
        except ExcludedDirectory as exc:
            issue(key, "tree", exc.reason)
        except ValueError:
            issue(key, "tree", "путь изменился во время обхода")
        finally:
            validation_s += time.perf_counter() - stage
        return None

    def report():
        nonlocal deadline, log_deadline, space_deadline, low, high
        now = time.monotonic()
        if now < deadline:
            return
        if not isinstance(pace, BackgroundPace):
            require_memory("walk")
        progress(count, len(snap.folders))
        deadline = now + 0.4
        if now >= space_deadline:
            space_deadline = now + space_interval
            try:
                free = space(root)
            except OSError as exc:
                LOG.warning("scan space sample unavailable code=%s", getattr(exc, "winerror", None) or exc.errno)
            else:
                low, high = min(low, free), max(high, free)
        if now >= log_deadline:
            LOG.info("scan progress files=%d folders=%d pending=%d incomplete=%d",
                     count, len(snap.folders), len(pending), len(snap.holes))
            log_deadline = now + 30

    def record(name, child, file_id, logical, allocated, links, modified):
        nonlocal count, rules
        bucket = totals
        if links > 1:
            previous = seen_links.get(file_id)
            if previous is not None:
                if previous[-1] != folder_index:
                    previous.append(folder_index)
                return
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
            keep(recent, (modified, child, allocated))
        if rules is None:
            rules = _folder_rules(directory)
        reason = _file_reason(name, logical, modified, snap.started, rules)
        if reason:
            keep(candidates, (allocated, child, logical, reason))

    while pending:
        if pace:
            pace.checkpoint()
        if cancelled():
            raise Cancelled()
        report()
        directory, key, parents = pending.pop()
        chain = (*parents, directory)
        check_private = directory == private_parent
        buffer = None
        rules = None
        denied = {}
        folder_index = len(snap.folders)
        if whole_drive and key.casefold().startswith(APP_ROOT + "/"):
            package_folders.add(folder_index)
        totals = snap.folders.setdefault(key, [0, 0, 0])
        try:
            # Revalidate ancestors too. A queued directory may have been
            # replaced by a junction since it was first enumerated.
            directory_info = checked_info()
            if directory_info is None:
                continue
            if journal and key != "." and not check_private and directory_info.st_ino:
                try:
                    cached = journal.lookup(directory_info, directory, verification_checkpoint)
                except usn.RecheckDirectory:
                    directory_info = checked_info()
                    if directory_info is None:
                        continue
                    cached = None
                if cached is not None:
                    for name, file_id, values in usn.entries(cached):
                        if pace:
                            pace.checkpoint()
                        if cancelled():
                            raise Cancelled()
                        child = key + "/" + name
                        if file_id:
                            record(name, child, file_id, *values)
                            journal.reused_files += 1
                        else:
                            pending.append((directory / name, child, chain))
                    continue
                if journal.used < journal.limit:
                    buffer = bytearray()
            stage = time.perf_counter()
            try:
                listing = os.scandir(directory)
            except PermissionError:
                if whole_drive and key.casefold() == APP_ROOT:
                    require_memory("packages")
                    packages = accounting.package_paths(directory)
                    for package in packages:
                        if package != private_dir:
                            pending.append((package, key + "/" + package.name, chain))
                    LOG.info("package inventory roots=%d", len(packages))
                    extra_s += time.perf_counter() - stage
                raise
            with listing as entries:
                listing_s += time.perf_counter() - stage
                while True:
                    stage = time.perf_counter()
                    entry = next(entries, None)
                    listing_s += time.perf_counter() - stage
                    if entry is None:
                        break
                    if pace:
                        pace.checkpoint()
                    if cancelled():
                        raise Cancelled()
                    report()
                    child = entry.name if key == "." else key + "/" + entry.name
                    if buffer is not None and (len(buffer) >= 4 * MIB or entry.name in ("", ".", "..")
                                               or any(c in entry.name for c in "/\\:")):
                        buffer = None
                    if check_private and Path(entry.path) == private_dir:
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
                        if buffer is not None:
                            usn.append_entry(buffer, entry.name)
                        pending.append((Path(entry.path), child, chain))
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        buffer = None
                        continue
                    measured += 1
                    stage = time.perf_counter()
                    try:
                        # DirEntry реализует PathLike. Для обычных файлов не разбираем полный путь.
                        logical, allocated, identity = file_measure(entry, info)
                    except OSError as exc:
                        if whole_drive and isinstance(exc, PermissionError):
                            denied[entry.name] = info.st_size
                        issue(key, "files", failure(exc))
                        continue
                    finally:
                        measure_s += time.perf_counter() - stage
                    file_id, links = identity or (0, 1)
                    if not file_id:
                        buffer = None
                    if buffer is not None:
                        usn.append_entry(buffer, entry.name, file_id, logical, allocated, links, info.st_mtime)
                    record(entry.name, child, file_id, logical, allocated, links, info.st_mtime)
            if buffer is not None:
                journal.store(directory_info, buffer)
        except OSError as exc:
            if directory == root:
                raise
            issue(key, "tree", failure(exc))
        if denied:
            stage = time.perf_counter()
            found = accounting.add_denied(closed_files, key, chain, directory_info, denied)
            if key == ".":
                root_files = found
            extra_s += time.perf_counter() - stage
    if cancelled():
        raise Cancelled()
    require_memory("finalize")
    _, final_info = checked_directory(root)
    if (final_info.st_dev, final_info.st_ino) != (volume, root_info.st_ino):
        LOG.warning("scan discarded reason=root_identity_changed")
        raise OSError("Во время сканирования сменился том или корневая папка")
    if root_files:
        stage = time.perf_counter()
        if not accounting.refresh_system_files(closed_files, root, final_info, root_files):
            issue(".", "files", accounting.UNVERIFIED)
        extra_s += time.perf_counter() - stage
    balance = accounting.disk_balance(root) if whole_drive else None
    if balance:
        snap.capacity, snap.free, reserved = balance
        if reserved:
            snap.extra_allocations[accounting.RESERVE] = reserved
    else:
        snap.capacity, snap.free = volume_space(root)
    if whole_drive:
        stage = time.perf_counter()
        amounts = accounting.unique_allocations(closed_files, SINGLE.iter_unpack(singles), seen_links)
        snap.extra_allocations.update(amounts)
        if package_folders:
            snap.package_bytes = sum(row[1] for i, row in enumerate(snap.folders.values())
                                     if i in package_folders)
            snap.package_bytes += sum(row[1] for row in seen_links.values()
                                      if all(i in package_folders for i in row[2:]))
        extra_s += time.perf_counter() - stage
        LOG.info("volume accounting extra_s=%.3f closed_bytes=%d reserved_bytes=%d package_bytes=%d",
                 extra_s, sum(amounts.values()), snap.extra_allocations.get(accounting.RESERVE, 0),
                 snap.package_bytes)
    snap.free_min, snap.free_max = min(low, snap.free), max(high, snap.free)
    snap.single_index = _encode_singles(singles)
    snap.hard_links = list(seen_links.values())
    snap.finished = time.time()
    snap.largest = sorted(biggest, reverse=True)
    snap.candidates = sorted(candidates, reverse=True)
    snap.recent = [(path, allocated) for _, path, allocated in sorted(recent, reverse=True)]
    progress(count, len(snap.folders))
    if counters is not None:
        counters["measured"] = measured
    LOG.info("scan stages elapsed_s=%.3f validation_s=%.3f checked_parts=%d listing_s=%.3f "
             "file_measure_s=%.3f attempts=%d throttle_s=%.3f",
             time.perf_counter() - started, validation_s, checked_parts, listing_s,
             measure_s, measured, getattr(pace, "waited", 0.0))
    if isinstance(pace, BackgroundPace):
        LOG.info("scan pace samples slow=%d medium=%d fast=%d cpu_peak_pct=%d overload_samples=%d",
                 pace.slow, pace.medium, pace.fast, pace.peak_load, pace.limited_samples)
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
