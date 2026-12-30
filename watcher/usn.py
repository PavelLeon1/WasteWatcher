"""Чтение уже существующего журнала NTFS без имён, административных прав и записи."""
import ctypes as ct
from array import array
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import stat
import struct
import sys
import time
import zlib

from . import accounting, platform_io as io

LOG = logging.getLogger("wastewatcher")
QUERY = 0x900F4
READ_UNPRIVILEGED = 0x903AB
CLOSE = 0x80000000
MAX_RANGE = 64 * 1024**2
MAX_IDS = 250_000
VERIFY_AFTER = 6 * 3600
MAX_AGE = 24 * 3600
# После первых шести часов допускаем только небольшую дельту от последнего снимка.
EXTENDED_RANGE = 8 * 1024**2
EXTENDED_IDS = 25_000
CACHE_LIMIT = 96 * 1024**2
REQUEST = struct.Struct("<qIIQQQHH4x")
HEADER = struct.Struct("<Qqqq")
V2 = struct.Struct("<IHHQQqqIIIIHH")
V3 = struct.Struct("<IHHQQQQqqIIIIHH")
# Для каждого каталога храним только записи непосредственных детей.
# Нулевой ID отмечает каталог. Имена приходят только из проверенного os.scandir.
ENTRY = struct.Struct("<HQ")
FILE = struct.Struct("<QQId")
BLOCK_SIZE = 64 * 1024
# ID, время изменения, блок, начало записи, длина, предыдущий элемент корзины.
ROW = struct.Struct("<QqIIII")

if os.name == "nt":
    from ctypes import wintypes as wt
    control = io.api("DeviceIoControl", wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD,
                     wt.LPVOID, wt.DWORD, ct.POINTER(wt.DWORD), wt.LPVOID)
    volume_info = io.api("GetVolumeInformationByHandleW", wt.BOOL, wt.HANDLE, wt.LPWSTR, wt.DWORD,
                         wt.LPVOID, wt.LPVOID, wt.LPVOID, wt.LPWSTR, wt.DWORD)


class InvalidJournal(Exception):
    pass


class RecheckDirectory(Exception):
    """После сверки нужно проверить путь заново перед обычным перечислением."""


@dataclass(frozen=True)
class Cursor:
    journal: int
    first: int
    end: int

    def covers(self, prior):
        return self.journal == prior.journal and self.first <= prior.end <= self.end


def parse_page(data, start, end, opened, dirty):
    if len(data) <= 8:
        raise InvalidJournal("short_page")
    through, = struct.unpack_from("<q", data)
    if through <= start:
        raise InvalidJournal("no_progress")
    pos, previous = 8, start - 1
    while pos < len(data):
        if len(data) - pos < 8:
            raise InvalidJournal("short_header")
        size, major, minor = struct.unpack_from("<IHH", data, pos)
        layout = V2 if major == 2 else V3 if major == 3 else None
        if not layout or minor or size < layout.size or size % 8 or size > len(data) - pos:
            raise InvalidJournal("record_format")
        row = layout.unpack_from(data, pos)
        if major == 3 and (row[4] or row[6]):
            raise InvalidJournal("wide_id")
        file_id, parent = row[3], row[4 if major == 2 else 5]
        usn, reason, length, offset = row[-8], row[-6], row[-2], row[-1]
        if (not file_id or not parent or not previous < usn < through or
                (length and (offset < layout.size or length % 2 or offset + length > size))):
            raise InvalidJournal("record_fields")
        if usn >= end:
            break
        if dirty is not None:
            dirty.update((file_id, parent))
        if reason & CLOSE:
            opened.discard(file_id)
        else:
            opened.add(file_id)
        if len(opened) > MAX_IDS or (dirty is not None and len(dirty) > MAX_IDS):
            raise InvalidJournal("too_many_ids")
        previous = usn
        pos += size
    return min(end, through)


class Journal:
    def __init__(self, root):
        self.root = root

    def __enter__(self):
        # Обычный дескриптор корневой папки без доступа к содержимому тома.
        self.handle = io.create(str(self.root), 0, 7, None, 3, 0x02200000, None)
        if self.handle == io.invalid:
            raise ct.WinError(ct.get_last_error())
        try:
            fs = ct.create_unicode_buffer(32)
            if not volume_info(self.handle, None, 0, None, None, None, fs, len(fs)):
                raise ct.WinError(ct.get_last_error())
            if fs.value != "NTFS":
                raise InvalidJournal("filesystem")
            self.buffer = ct.create_string_buffer(256 * 1024)
            return self
        except BaseException:
            io.close(self.handle)
            raise

    def __exit__(self, *args):
        io.close(self.handle)

    def call(self, code, request=b""):
        size = wt.DWORD()
        if not control(self.handle, code, request or None, len(request), self.buffer,
                       len(self.buffer), ct.byref(size), None):
            raise ct.WinError(ct.get_last_error())
        return self.buffer[:size.value]

    def query(self):
        raw = self.call(QUERY)
        if len(raw) < 56:
            raise InvalidJournal("short_query")
        journal, first, end, lowest = HEADER.unpack_from(raw)
        if not journal or not 0 <= first <= end or not 0 <= lowest <= end:
            raise InvalidJournal("invalid_bounds")
        return Cursor(journal, max(first, lowest), end)

    def read(self, cursor, start, opened, dirty, cancelled):
        if not cursor.first <= start <= cursor.end or cursor.end - start > MAX_RANGE:
            raise InvalidJournal("range_limit")
        while start < cursor.end:
            if cancelled():
                from .scanning import Cancelled
                raise Cancelled()
            request = REQUEST.pack(start, 0xffffffff, 0, 0, 0, cursor.journal, 2, 3)
            start = parse_page(self.call(READ_UNPRIVILEGED, request), start, cursor.end, opened, dirty)


def append_entry(buffer, name, file_id=0, logical=0, allocated=0, links=0, modified=0):
    raw = name.encode("utf-8", "surrogatepass")
    buffer.extend(ENTRY.pack(len(raw), file_id))
    buffer.extend(raw)
    if file_id:
        buffer.extend(FILE.pack(logical, allocated, links, modified))


def entries(data):
    pos = 0
    while pos < len(data):
        length, file_id = ENTRY.unpack_from(data, pos)
        pos += ENTRY.size
        name = data[pos:pos+length].decode("utf-8", "surrogatepass")
        pos += length
        if file_id:
            yield name, file_id, FILE.unpack_from(data, pos)
            pos += FILE.size
        else:
            yield name, 0, None


def touches(data, dirty, *, verify=False):
    """При сверке сразу отправляем папки с известными жёсткими ссылками на обычный обход."""
    pos = 0
    while pos < len(data):
        length, file_id = ENTRY.unpack_from(data, pos)
        if file_id in dirty:
            return True
        pos += ENTRY.size + length
        if file_id:
            if verify and FILE.unpack_from(data, pos)[2] != 1:
                return True
            pos += FILE.size
    return False


def _matches_entry(entry, file_id, values):
    flags = entry.attrs
    if flags & (io.INDIRECT_FLAGS | io.RECALL_ON_OPEN):
        return False
    if not file_id:
        return bool(flags & stat.FILE_ATTRIBUTE_DIRECTORY)
    if flags & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_SPARSE_FILE |
                stat.FILE_ATTRIBUTE_COMPRESSED):
        return False
    logical, allocated, links, modified = values
    # FILE_ID_BOTH_DIR_INFO не сообщает число ссылок. Для общих файлов
    # нужен обычный замер по дескриптору и повторная дедупликация.
    written = (entry.times[2] - 116444736000000000) / 10_000_000
    return (links == 1 and entry.file_id == file_id and entry.length == logical
            and entry.allocated == allocated and abs(written - modified) <= 0.000001)


def _verify_directory(directory, info, data, buf, checkpoint):
    """Проверяем все записи по порядку, без второй копии списка или чтения содержимого."""
    cached = entries(data)
    try:
        with accounting.directory_handle(directory, info) as handle:
            while io.extended(handle, 10, buf, len(buf)):
                for name, entry in accounting.directory_records(buf):
                    if name in (".", ".."):
                        continue
                    checkpoint()
                    item = next(cached, None)
                    if item is None or name != item[0] or not _matches_entry(entry, item[1], item[2]):
                        return False
            return ct.get_last_error() == 18 and next(cached, None) is None
    except (OSError, ValueError):
        return False


class PackedRows:
    """Плоский индекс по ID и сжатые блоки в порядке обхода."""

    def __init__(self, limit):
        self.heads = array("I", [0]) * max(1, min(65536, limit // 1024))
        self.index = bytearray()
        self.blocks = []
        self.pending = bytearray()
        self.decoded = None
        self.current = -1

    def __len__(self):
        return len(self.index) // ROW.size

    def __contains__(self, key):
        return self.get(key) is not None

    def _flush(self):
        if self.pending:
            self.blocks.append((len(self.pending), zlib.compress(self.pending, 1)))
            self.pending.clear()

    def add(self, key, modified, data):
        if self.pending and len(self.pending) + len(data) > BLOCK_SIZE:
            self._flush()
        bucket = hash(key) % len(self.heads)
        self.index.extend(ROW.pack(key, modified, len(self.blocks), len(self.pending),
                                   len(data), self.heads[bucket]))
        self.heads[bucket] = len(self)
        self.pending.extend(data)

    def _block(self, number):
        if number == len(self.blocks):
            return self.pending
        if self.current != number:
            length, compressed = self.blocks[number]
            try:
                stream = zlib.decompressobj()
                data = stream.decompress(compressed, length + 1)
            except zlib.error as exc:
                raise InvalidJournal("cache_compression") from exc
            if len(data) != length or not stream.eof or stream.unused_data:
                raise InvalidJournal("cache_size")
            self.decoded, self.current = data, number
        return self.decoded

    def get(self, key):
        slot = self.heads[hash(key) % len(self.heads)]
        # При длинной цепочке коллизий безопаснее заново перечислить папку.
        for _ in range(64):
            if not slot:
                return None
            identity, modified, block, offset, size, slot = ROW.unpack_from(self.index, (slot - 1) * ROW.size)
            if identity == key:
                if not size:
                    return modified, b""
                raw = self._block(block)
                if offset + size > len(raw):
                    raise InvalidJournal("cache_bounds")
                return modified, bytes(raw[offset:offset+size])
        return None

    def seal(self):
        self._flush()
        self.decoded, self.current = None, -1

    def storage_bytes(self):
        size = sys.getsizeof
        return (size(self.heads) + size(self.index) + size(self.pending) + size(self.blocks)
                + sum(size(pair) + size(pair[0]) + size(pair[1]) for pair in self.blocks))


class Cache:
    """Один том. Рабочее состояние публикуется только после сохранения снимка."""
    def __init__(self):
        self.last = None
        self.limit = CACHE_LIMIT
        self.restore_pending = True
        self.checkpointed = False

    def release_saved(self):
        """После сброса восстановление проходит все обычные проверки журнала и тома."""
        if self.checkpointed and self.last is not None:
            self.last = None
            self.restore_pending = True
            self.checkpointed = False
            LOG.info("usn checkpoint released reason=low_memory")

    def begin(self, root, info, cancelled):
        if os.name != "nt" or root != Path(root.anchor) or io.drive_type(str(root)) != 3:
            return None
        identity = (info.st_dev, info.st_ino)
        try:
            with Journal(root) as journal:
                cursor = journal.query()
                previous = self.last
                now = time.monotonic()
                age = 0
                reason = None
                if previous:
                    wall_age = time.time() - previous.full_wall
                    age = max(now - previous.full_at, wall_age)
                    if previous.identity != identity or not cursor.covers(previous.cursor):
                        reason = "identity_or_gap"
                    elif wall_age < 0 or now < previous.full_at or age >= MAX_AGE:
                        reason = "age"
                    elif age >= VERIFY_AFTER and cursor.end - previous.cursor.end > EXTENDED_RANGE:
                        reason = "extended_range"
                if reason:
                    LOG.info("usn full reason=%s age_s=%.0f", reason, age)
                    previous = None
                run = Pass(identity, cursor, previous, now, self.limit, age=age)
                # При первом обходе находим файлы с незавершёнными сериями записи.
                start = previous.cursor.end if previous else cursor.first
                journal.read(cursor, start, run.opened, run.dirty if previous else None, cancelled)
                if previous and age >= VERIFY_AFTER and len(run.dirty) > EXTENDED_IDS:
                    LOG.info("usn full reason=extended_ids changed=%d", len(run.dirty))
                    previous = None
                    run = Pass(identity, cursor, None, now, self.limit)
                    start = cursor.first
                    journal.read(cursor, start, run.opened, None, cancelled)
                if not journal.query().covers(cursor):
                    raise InvalidJournal("rotated")
                LOG.info("usn mode=%s span=%d changed=%d open=%d read_s=%.3f age_s=%.0f verify=%d",
                         "incremental" if previous else "full", cursor.end-start, len(run.dirty),
                         len(run.opened), time.monotonic()-now, age if previous else 0, run.verify)
                return run
        except (OSError, InvalidJournal) as exc:
            failure(exc)
            self.last = None
            return None


def failure(exc):
    reason = str(exc) if isinstance(exc, InvalidJournal) else getattr(exc, "winerror", None) or exc.errno
    LOG.info("usn full reason=%s", reason)


class Pass:
    def __init__(self, identity, cursor, previous, now, limit, *, age=0):
        self.identity, self.cursor = identity, cursor
        self.full_at = previous.full_at if previous else now
        self.full_wall = previous.full_wall if previous else time.time()
        # После чтения с диска предыдущая сверка не предполагается. Повторяем
        # её для старой базы, даже если процесс был перезапущен совсем недавно.
        self.verified_age = previous.verified_age if previous else 0
        self.verify = previous is not None and age - self.verified_age >= VERIFY_AFTER
        if self.verify:
            self.verified_age = age
        self.checked = self.rechecked = 0
        self.verification_seconds = 0.0
        self.buffer = ct.create_string_buffer(65536) if self.verify else None
        self.opened = previous.opened.copy() if previous else set()
        self.dirty = self.opened.copy()
        self.source = previous.rows if previous else None
        self.rows = PackedRows(limit)
        self.limit = limit
        self.used = self.reused = self.reused_files = 0

    def lookup(self, info, directory=None, checkpoint=None):
        key = info.st_ino
        if self.source is None or key in self.dirty:
            return None
        row = self.source.get(key)
        if row is None or row[0] != info.st_mtime_ns or touches(row[1], self.dirty, verify=self.verify):
            return None
        if self.verify:
            if directory is None or checkpoint is None:
                return None
            self.checked += 1
            started = time.perf_counter()
            matches = _verify_directory(directory, info, row[1], self.buffer, checkpoint)
            self.verification_seconds += time.perf_counter() - started
            if not matches:
                self.rechecked += 1
                raise RecheckDirectory()
        self.reused += 1
        self.store(info, row[1])
        return row[1]

    def store(self, info, data):
        # Сохраняем прежний лимит по несжатым данным и числу записей.
        if not (0 < info.st_ino < 2**64 and -(2**63) <= info.st_mtime_ns < 2**63):
            return
        cost = len(data) + 240
        if self.used + cost <= self.limit:
            self.rows.add(info.st_ino, info.st_mtime_ns, data)
            self.used += cost

    def finish(self, root):
        self.source = None
        self.buffer = None
        self.dirty.clear()
        self.rows.seal()
        if self.verify:
            LOG.info("usn verification checked_dirs=%d remeasured_dirs=%d elapsed_s=%.3f",
                     self.checked, self.rechecked, self.verification_seconds)
        LOG.info("usn reused_dirs=%d reused_files=%d cached_dirs=%d budget_used=%d packed_bytes=%d",
                 self.reused, self.reused_files, len(self.rows), self.used, self.rows.storage_bytes())
        try:
            with Journal(root) as journal:
                if not journal.query().covers(self.cursor):
                    raise InvalidJournal("gap_during_scan")
            return True
        except (OSError, InvalidJournal) as exc:
            failure(exc)
            return False
