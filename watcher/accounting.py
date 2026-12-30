"""Supplement whole-drive scans with read-only Windows metadata."""
import ctypes as ct
import logging
import os
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import platform_io as io

LOG = logging.getLogger("wastewatcher")
RESERVE = "Резерв тома"
SYSTEM_FILES = {"pagefile.sys": "Файл подкачки", "swapfile.sys": "Файл swapfile.sys",
                "hiberfil.sys": "Файл гибернации"}
UNVERIFIED = "не удалось подтвердить размер системного файла"


class DiskSpace(ct.Structure):
    # DISK_SPACE_INFORMATION, in allocation units.
    _fields_ = [(name, ct.c_uint64) for name in (
        "total", "available", "pool_unavailable", "caller_total", "caller_available",
        "caller_pool_unavailable", "used", "reserved", "storage_reserve", "committed",
        "pool_available")] + [("sectors", ct.c_uint32), ("sector_bytes", ct.c_uint32)]

    def balance(self):
        unit = self.sectors * self.sector_bytes
        if (not unit or not self.total or self.pool_unavailable or
                self.total != self.available + self.used + self.reserved):
            return None
        return self.total * unit, self.available * unit, self.reserved * unit


def disk_balance(root):
    if os.name == "nt" and hasattr(io.kernel, "GetDiskSpaceInformationW"):
        query = io.api("GetDiskSpaceInformationW", ct.c_long, io.wt.LPCWSTR, ct.POINTER(DiskSpace))
        info = DiskSpace()
        status = query(str(root), ct.byref(info))
        if status == 0 and (balance := info.balance()):
            return balance
        LOG.info("volume balance unavailable status=%d", status)
    return None


class DirectoryEntry(ct.Structure):
    # FILE_ID_BOTH_DIR_INFO followed by a variable-length UTF-16 name.
    _fields_ = [("next", ct.c_uint32), ("index", ct.c_uint32), ("times", ct.c_int64 * 4),
                ("length", ct.c_int64), ("allocated", ct.c_int64), ("attrs", ct.c_uint32),
                ("name_bytes", ct.c_uint32), ("ea", ct.c_uint32), ("short_length", ct.c_byte),
                ("short_name", ct.c_uint16 * 12), ("file_id", ct.c_uint64)]


def directory_records(buf):
    pos, header = 0, ct.sizeof(DirectoryEntry)
    while True:
        if pos + header > len(buf):
            raise ValueError("Incomplete directory record")
        entry = DirectoryEntry.from_buffer(buf, pos)
        limit = pos + entry.next if entry.next else len(buf)
        start = pos + header
        if (limit > len(buf) or entry.name_bytes % 2 or not entry.name_bytes or
                start + entry.name_bytes > limit):
            raise ValueError("Invalid directory record length")
        name = buf[start:start + entry.name_bytes].decode("utf-16-le", "surrogatepass")
        yield name, entry
        if not entry.next:
            break
        pos = limit


@contextmanager
def directory_handle(path, info):
    """Родители уже проверены вызывающим кодом. Сверяем сам открытый каталог."""
    # FILE_LIST_DIRECTORY, share all, OPEN_EXISTING, directory handle,
    # OPEN_REPARSE_POINT, OPEN_NO_RECALL.
    handle = io.create(io.native_path(path), 1, 7, None, 3, 0x02300000, None)
    if handle == io.invalid:
        raise ct.WinError(ct.get_last_error())
    try:
        basic = io.Basic()
        if not io.by_handle(handle, ct.byref(basic)):
            raise ct.WinError(ct.get_last_error())
        if (not basic.attrs & stat.FILE_ATTRIBUTE_DIRECTORY or basic.attrs & io.INDIRECT_FLAGS
                or basic.volume != (info.st_dev & 0xFFFFFFFF)
                or (basic.id_hi << 32 | basic.id_lo) != info.st_ino):
            raise ValueError("directory_changed")
        yield handle
    finally:
        io.close(handle)


def directory_allocations(chain, expected, denied, *, by_id=False):
    """Re-list just the affected directory, without opening any denied file."""
    info = io.check_directory_chain(chain)
    if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
        return {}
    with directory_handle(chain[-1], info) as handle:
        excluded = (io.INDIRECT_FLAGS | io.RECALL_ON_OPEN | stat.FILE_ATTRIBUTE_DIRECTORY |
                    stat.FILE_ATTRIBUTE_SPARSE_FILE | stat.FILE_ATTRIBUTE_COMPRESSED)
        found = {}
        buf = ct.create_string_buffer(65536)
        while io.extended(handle, 10, buf, len(buf)):  # FileIdBothDirectoryInfo
            for name, entry in directory_records(buf):
                # В первый раз сверяем длину с результатом scandir. При повторном
                # чтении размер может измениться, но идентификатор должен совпасть.
                if (name in denied and (entry.file_id if by_id else entry.length) == denied[name] and entry.file_id
                        and entry.allocated > 0 and not entry.attrs & excluded):
                    found[name] = (entry.file_id, entry.allocated)
            if len(found) == len(denied):
                return found
        if ct.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ct.WinError(ct.get_last_error())
        return found


def category(folder, name):
    if folder == ".":
        label = SYSTEM_FILES.get(name.casefold())
        if label:
            return label
    return {"windows/system32/winevt/logs": "Журналы событий Windows",
            "program files (x86)/google/googleupdater/crx_cache": "Кэш Google Update",
            "program files/google/googleupdater/crx_cache": "Кэш Google Update"}.get(
                folder.casefold(), "Прочие закрытые файлы")


def add_denied(records, folder, chain, info, denied):
    try:
        found = directory_allocations(chain, info, denied)
    except (OSError, ValueError) as exc:
        LOG.info("directory allocation unavailable code=%s", getattr(exc, "winerror", None))
        return {}
    for name, (file_id, amount) in found.items():
        value = (category(folder, name), amount)
        if records.setdefault(file_id, value) != value:
            records[file_id] = None  # Conflicting observations.
    return found


def refresh_system_files(records, root, info, original):
    """Сверить закрытые системные файлы по метаданным корня перед замером тома."""
    expected = {name: pair[0] for name, pair in original.items() if name.casefold() in SYSTEM_FILES}
    if not expected:
        return True
    try:
        current = directory_allocations((root,), info, expected, by_id=True)
    except (OSError, ValueError):
        current = {}
    changed = omitted = 0
    for name, file_id in expected.items():
        label = SYSTEM_FILES[name.casefold()]
        row = current.get(name)
        if (not row or row[0] != file_id or row[1] <= 0
                or records.get(file_id) != (label, original[name][1])):
            # Не восстанавливаем конфликтующие записи и не переносим старый размер.
            records[file_id] = None
            omitted += 1
            continue
        records[file_id] = (label, row[1])
        changed += row[1] != original[name][1]
    LOG.info("system allocation check files=%d changed=%d omitted=%d", len(expected), changed, omitted)
    return not omitted


def unique_allocations(records, singles, shared):
    if not records:
        return {}
    for file_id, _ in singles:
        records.pop(file_id, None)
    totals = {}
    for file_id, value in records.items():
        if value and file_id not in shared:
            label, amount = value
            totals[label] = totals.get(label, 0) + amount
    return totals


def package_paths(directory):
    """Only direct registered children of the inaccessible WindowsApps root."""
    if (not os.environ.get("SystemRoot") or not os.environ.get("ProgramFiles")
            or directory != Path(os.environ["ProgramFiles"]) / "WindowsApps"):
        return []
    system = Path(os.environ["SystemRoot"]) / "System32"
    shell = system / "WindowsPowerShell/v1.0/powershell.exe"
    command = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
               "Get-AppxPackage -ErrorAction Stop | Select-Object -ExpandProperty InstallLocation")
    try:
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", command],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                                cwd=system, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        paths = {Path(p) for p in result.stdout.decode("utf-8-sig").splitlines()}
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        LOG.info("package inventory unavailable reason=%s", type(exc).__name__)
        return []
    return sorted(p for p in paths if p.parent == directory and not p.name.endswith((".", " "))
                  and ":" not in p.name)
