"""Локальная контрольная точка USN. Только метаданные, без исполняемой сериализации."""
import ctypes as ct
from hashlib import sha256
import logging
import math
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import time

from . import usn

LOG = logging.getLogger("wastewatcher")
MAGIC = b"WWUSN\x01\r\n"
# Версия, начало последнего полного обхода, окончание снимка, запись кэша,
# журнал и его границы, число открытых файлов, строк, блоков, размер таблицы.
HEADER = struct.Struct("<8sdddQqqIIII")
ID = struct.Struct("<Q")
BLOCK = struct.Struct("<II")
FILE_LIMIT = 32 * 1024**2
TOTAL_LIMIT = 96 * 1024**2
MAX_BLOCK = 4 * 1024**2 + 2048
DIGEST = 32
ERRORS = (OSError, sqlite3.Error, ValueError, OverflowError, struct.error, usn.InvalidJournal, MemoryError)


class _Blob(ct.Structure):
    _fields_ = [("size", ct.c_uint32), ("data", ct.c_void_p)]


def _dpapi(data, context, *, protect):
    # DPAPI текущего пользователя, без UI и без флага LOCAL_MACHINE.
    crypt = ct.WinDLL("crypt32", use_last_error=True)
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    fn.argtypes = [ct.POINTER(_Blob), ct.c_void_p, ct.POINTER(_Blob), ct.c_void_p,
                   ct.c_void_p, ct.c_uint32, ct.POINTER(_Blob)]
    fn.restype = ct.c_int
    free = usn.io.api("LocalFree", ct.c_void_p, ct.c_void_p)
    source = _Blob(len(data), ct.addressof(ct.c_char.from_buffer(data)))
    entropy = _Blob(len(context), ct.cast(ct.c_char_p(context), ct.c_void_p))
    result = _Blob()
    if not fn(ct.byref(source), None, ct.byref(entropy), None, None, 1, ct.byref(result)):
        raise ct.WinError(ct.get_last_error())
    try:
        if not 0 < result.size <= FILE_LIMIT:
            raise usn.InvalidJournal("protected_size")
        return bytearray((ct.c_ubyte * result.size).from_address(result.data))
    finally:
        if not protect:
            ct.memset(result.data, 0, result.size)
        free(result.data)


def _path(store, root):
    letter = root.drive[:1].upper()
    if root != Path(root.anchor) or len(letter) != 1 or letter not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        raise usn.InvalidJournal("scope")
    return store.directory / f"usn-{letter}.bin"


def _context(store, root, identity):
    # В том числе привязка к экземпляру базы и каталогу истории.
    return repr(("WasteWatcher.USN.1", root.drive.upper(), identity,
                 store.identity, store._file_identity)).encode("ascii")


def _encode(run, finished, cancelled):
    rows = run.rows
    if not rows or rows.pending or run.used > usn.CACHE_LIMIT:
        raise usn.InvalidJournal("unsealed")
    # Учитываем время работы процесса даже после перевода системных часов назад.
    now = time.time()
    full = min(run.full_wall, now - (time.monotonic() - run.full_at))
    if not 0 < full <= finished <= now or now - full >= usn.MAX_AGE:
        raise usn.InvalidJournal("age")
    data = bytearray(HEADER.pack(MAGIC, full, finished, now, run.cursor.journal,
                                 run.cursor.first, run.cursor.end, len(run.opened), len(rows),
                                 len(rows.blocks), len(rows.heads)))
    for key in run.opened:
        data.extend(ID.pack(key))
    if len(data) + len(rows.index) > FILE_LIMIT:
        raise usn.InvalidJournal("index_limit")
    data.extend(rows.index)
    for length, block in rows.blocks:
        if cancelled() or len(data) + len(block) + BLOCK.size + DIGEST > FILE_LIMIT:
            raise usn.InvalidJournal("cancelled_or_too_large")
        data.extend(BLOCK.pack(length, len(block)))
        data.extend(block)
    data.extend(sha256(data).digest())
    return data


def _validate_entries(raw):
    # Восстановленная запись никогда не должна менять область обхода.
    pos = 0
    while pos < len(raw):
        length, key = usn.ENTRY.unpack_from(raw, pos)
        pos += usn.ENTRY.size
        if not 0 < length <= 1024 or pos + length > len(raw):
            raise usn.InvalidJournal("entry_size")
        name = bytes(raw[pos:pos+length]).decode("utf-8", "surrogatepass")
        if not name.rstrip(" .") or any(c in name for c in "/\\:\0"):
            raise usn.InvalidJournal("entry_name")
        pos += length
        if key:
            _, _, links, modified = usn.FILE.unpack_from(raw, pos)
            if not links or not math.isfinite(modified):
                raise usn.InvalidJournal("entry_values")
            pos += usn.FILE.size


def _decode(data, identity, finished, limit, cancelled):
    view = memoryview(data)[:-DIGEST]
    if len(data) > FILE_LIMIT or sha256(view).digest() != data[-DIGEST:]:
        raise usn.InvalidJournal("digest")
    magic, full, at, saved, journal, first, end, opened, count, blocks, buckets = HEADER.unpack_from(view)
    now = time.time()
    if magic != MAGIC or at != finished or not journal or not 0 <= first <= end:
        raise usn.InvalidJournal("snapshot")
    if not 0 < full <= at <= saved <= now or now - full >= usn.MAX_AGE:
        raise usn.InvalidJournal("age")
    if (opened > usn.MAX_IDS or not 0 < count <= limit // 240 or blocks > count
            or buckets != max(1, min(65536, limit // 1024))):
        raise usn.InvalidJournal("bounds")
    state = usn.Pass(identity, usn.Cursor(journal, first, end), None,
                     time.monotonic() - (now - full), limit)
    state.full_wall = full
    pos = HEADER.size
    for _ in range(opened):
        state.opened.add(ID.unpack_from(view, pos)[0])
        pos += ID.size
    if len(state.opened) != opened or 0 in state.opened:
        raise usn.InvalidJournal("open_ids")
    rows = state.rows
    size = count * usn.ROW.size
    rows.index.extend(view[pos:pos+size])
    pos += size
    state.used = count * 240
    for _ in range(blocks):
        raw, packed = BLOCK.unpack_from(view, pos)
        pos += BLOCK.size
        state.used += raw
        if not 0 < raw <= MAX_BLOCK or state.used > limit or not packed or pos + packed > len(view):
            raise usn.InvalidJournal("block_bounds")
        rows.blocks.append((raw, bytes(view[pos:pos+packed])))
        pos += packed
    if pos != len(view):
        raise usn.InvalidJournal("trailing_data")

    # Проверяем весь индекс до первого обращения к файловой системе по именам из кэша.
    block = offset = 0
    for slot, (key, _, number, start, size, prior) in enumerate(usn.ROW.iter_unpack(rows.index), 1):
        if slot % 1024 == 0 and cancelled():
            from .scanning import Cancelled
            raise Cancelled()
        bucket = hash(key) % buckets
        if not key or rows.heads[bucket] != prior:
            raise usn.InvalidJournal("chain")
        rows.heads[bucket] = slot
        if number == block + 1 and block < blocks and offset == rows.blocks[block][0]:
            block, offset = number, 0
        if (number != block or start != offset or
                (size and (block >= blocks or offset + size > rows.blocks[block][0]))):
            raise usn.InvalidJournal("offset")
        if size:
            _validate_entries(memoryview(rows._block(block))[offset:offset+size])
        offset += size
    if blocks and (block != blocks - 1 or offset != rows.blocks[block][0]):
        raise usn.InvalidJournal("block_tail")
    rows.seal()
    return state


def _report(stage, exc):
    reason = str(exc) if isinstance(exc, usn.InvalidJournal) else type(exc).__name__
    LOG.info("usn checkpoint %s skipped reason=%s", stage, reason)


def restore(store, root, info, limit, cancelled):
    from .history import safe_file
    try:
        start = time.monotonic()
        path = _path(store, root)
        store._checked_storage()
        safe_file(path)
        if not path.exists():
            return None
        identity = info.st_dev, info.st_ino
        with store.connection() as db:
            row = db.execute("""SELECT at FROM snaps WHERE target=? AND volume=?
                                ORDER BY at DESC,id DESC LIMIT 1""",
                             (os.path.normcase(str(root)), str(info.st_dev))).fetchone()
        if not row:
            raise usn.InvalidJournal("no_snapshot")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if opened.st_nlink != 1 or not os.path.samestat(opened, path.lstat()):
                raise usn.InvalidJournal("file_changed")
            size = opened.st_size
            if not 0 < size <= FILE_LIMIT:
                raise usn.InvalidJournal("file_size")
            encrypted = bytearray(size)
            if stream.readinto(encrypted) != size or stream.read(1):
                raise usn.InvalidJournal("short_file")
        data = _dpapi(encrypted, _context(store, root, identity), protect=False)
        del encrypted
        state = _decode(data, identity, row[0], limit, cancelled)
        LOG.info("usn checkpoint loaded bytes=%d dirs=%d age_s=%.0f elapsed_s=%.3f",
                 size, len(state.rows), time.time()-state.full_wall, time.monotonic()-start)
        return state
    except ERRORS as exc:
        _report("load", exc)
        return None


def save(store, root, run, finished, cancelled):
    from .history import CAPACITY_HEADROOM, safe_file
    try:
        start = time.monotonic()
        path = _path(store, root)
        store._checked_storage()
        safe_file(path)
        data = _encode(run, finished, cancelled)
        if shutil.disk_usage(store.directory).free < len(data) + CAPACITY_HEADROOM:
            raise usn.InvalidJournal("free_space")
        encrypted = _dpapi(data, _context(store, root, run.identity), protect=True)
        del data
        others = sum(p.lstat().st_size for p in store.directory.glob("usn-?.bin") if p != path)
        if others + len(encrypted) > TOTAL_LIMIT:
            raise usn.InvalidJournal("disk_budget")
        if cancelled():
            return
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=store.directory, prefix="usn-", suffix=".tmp",
                                             delete=False) as stream:
                temp = Path(stream.name)
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            if cancelled():
                return
            store._checked_storage()
            safe_file(path)
            safe_file(temp)
            os.replace(temp, path)
            temp = None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        LOG.info("usn checkpoint saved bytes=%d elapsed_s=%.3f", len(encrypted), time.monotonic()-start)
        return True
    except ERRORS as exc:
        _report("save", exc)
