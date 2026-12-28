"""Read-only filesystem measurements. No file contents or volume handles."""
import ctypes as ct
import hashlib
import logging
import os
import stat
import threading
from contextlib import contextmanager
from pathlib import Path


# RECALL_ON_OPEN has the same value as EA in non-enumeration metadata.
RECALL_ON_OPEN = 0x40000
RECALL_ON_DATA_ACCESS = 0x400000
INDIRECT_FLAGS = stat.FILE_ATTRIBUTE_OFFLINE | stat.FILE_ATTRIBUTE_REPARSE_POINT | RECALL_ON_DATA_ACCESS

# FILE_ATTRIBUTE_* and IO_REPARSE_TAG_* (WinNT.h; [MS-FSCC], Reparse Tags).
# Interpret only tags that don't require opening the object or its target.
_SYMLINK = "символическая ссылка"
_ATTRIBUTE_REASONS = {
    RECALL_ON_OPEN: "загрузка при открытии",
    RECALL_ON_DATA_ACCESS: "загрузка при обращении к данным",
    stat.FILE_ATTRIBUTE_OFFLINE: "данные помечены как недоступные локально (OFFLINE)",
}
_LINK_TAG_REASONS = {
    0xA000000C: _SYMLINK,  # IO_REPARSE_TAG_SYMLINK
    0xA0000003: "точка подключения или перенаправления каталога",  # IO_REPARSE_TAG_MOUNT_POINT
}
_CLOUD = "объект облачной синхронизации"
_PLACEHOLDER = "объект-заполнитель Windows"
_OTHER_REPARSE = "особый объект файловой системы Windows (reparse point)"
INDIRECT_REASONS = frozenset((
    *_ATTRIBUTE_REASONS.values(), *_LINK_TAG_REASONS.values(), _CLOUD, _PLACEHOLDER, _OTHER_REPARSE,
))


class ExcludedDirectory(ValueError):
    def __init__(self, path, reason):
        super().__init__(f"Каталог исключён из обхода: {path} ({reason})")
        self.reason = reason


class ChangedFile(OSError):
    pass


def indirect(info, *, path=None):
    return indirect_reason(info, path=path) is not None


def indirect_reason(info, *, path=None):
    """DirEntry attributes by default. Supply the path for lstat metadata."""
    if stat.S_ISLNK(info.st_mode):
        return _SYMLINK
    flags = getattr(info, "st_file_attributes", 0)
    if not flags & (INDIRECT_FLAGS | RECALL_ON_OPEN):
        return None
    tag = getattr(info, "st_reparse_tag", 0)
    if path is not None and os.name == "nt" and path.name and flags & RECALL_ON_OPEN:
        # In lstat the same bit can mean extended attributes. Only the
        # directory listing can confirm it means recall on open. Don't
        # enumerate again when another attribute already forces a skip.
        if flags & INDIRECT_FLAGS:
            flags &= ~RECALL_ON_OPEN
        else:
            listed = listed_attributes(path)
            if (listed ^ flags) & stat.FILE_ATTRIBUTE_DIRECTORY:
                return "путь изменился во время обхода"
            flags, tag = listed, 0
    if flags & stat.FILE_ATTRIBUTE_REPARSE_POINT and tag in _LINK_TAG_REASONS:
        return _LINK_TAG_REASONS[tag]
    for attribute, reason in _ATTRIBUTE_REASONS.items():
        if flags & attribute:
            return reason
    if flags & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        if (tag & ~0x0000F000) == 0x9000001A:  # IO_REPARSE_TAG_CLOUD and CLOUD_1 through CLOUD_F
            return _CLOUD
        if tag == 0x80000015:  # IO_REPARSE_TAG_FILE_PLACEHOLDER (legacy Windows Shell)
            return _PLACEHOLDER
        return _OTHER_REPARSE
    return None


def checked_root(path):
    return checked_directory(path)[0]


def checked_directory(path):
    """Return the validated path and the leaf metadata from this check only."""
    root = Path(os.path.abspath(path))
    return root, check_directory_chain((*reversed(root.parents), root))


def check_directory_chain(chain, *, volume_scan=False):
    """Recheck a full chain of absolute paths, from the drive to the leaf."""
    root = chain[-1]
    if os.name == "nt" and (root.drive.startswith("\\") or len(root.drive) != 2):
        raise ValueError("Выберите каталог на локальном диске.")
    if os.name == "nt" and drive_type(root.anchor) == 4:  # DRIVE_REMOTE
        raise ValueError("Сетевые диски исключены из локального наблюдения.")
    # При обходе тома у каждого предка заново запрашиваем те же lstat-данные.
    # Простые каталоги не требуют разбора признаков ссылок и облачных файлов.
    fast = volume_scan and os.name == "nt"
    special = INDIRECT_FLAGS | RECALL_ON_OPEN
    for part in chain:
        info = os.lstat(str(part)) if fast else part.lstat()
        if fast and stat.S_ISDIR(info.st_mode) and not info.st_file_attributes & special:
            continue
        reason = indirect_reason(info, path=part)
        if reason or not stat.S_ISDIR(info.st_mode):
            raise ExcludedDirectory(part, reason or "не каталог")
    return info


if os.name == "nt":
    from ctypes import wintypes as wt

    kernel = ct.WinDLL("kernel32", use_last_error=True)

    def api(name, result, *args):
        fn = getattr(kernel, name)
        fn.restype = result
        fn.argtypes = args
        return fn

    create = api("CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD,
                 wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
    close = api("CloseHandle", wt.BOOL, wt.HANDLE)
    find_first = api("FindFirstFileW", wt.HANDLE, wt.LPCWSTR, ct.POINTER(wt.WIN32_FIND_DATAW))
    find_close = api("FindClose", wt.BOOL, wt.HANDLE)
    by_handle = api("GetFileInformationByHandle", wt.BOOL, wt.HANDLE, wt.LPVOID)
    extended = api("GetFileInformationByHandleEx", wt.BOOL, wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD)
    disk_space = api("GetDiskFreeSpaceExW", wt.BOOL, wt.LPCWSTR, wt.LPVOID, wt.LPVOID, wt.LPVOID)
    drive_type = api("GetDriveTypeW", wt.UINT, wt.LPCWSTR)
    change_start = api("FindFirstChangeNotificationW", wt.HANDLE, wt.LPCWSTR, wt.BOOL, wt.DWORD)
    change_next = api("FindNextChangeNotification", wt.BOOL, wt.HANDLE)
    change_close = api("FindCloseChangeNotification", wt.BOOL, wt.HANDLE)
    wait_one = api("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    create_event = api("CreateEventW", wt.HANDLE, wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR)
    open_event = api("OpenEventW", wt.HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)
    set_event = api("SetEvent", wt.BOOL, wt.HANDLE)
    current_thread = api("GetCurrentThread", wt.HANDLE)
    tick_count = api("GetTickCount64", ct.c_ulonglong)
    set_thread_priority = api("SetThreadPriority", wt.BOOL, wt.HANDLE, ct.c_int)

    class PowerStatus(ct.Structure):
        _fields_ = [("ac", wt.BYTE), ("battery", wt.BYTE), ("percent", wt.BYTE),
                    ("saver", wt.BYTE), ("remaining", wt.DWORD), ("full", wt.DWORD)]

    power_status = api("GetSystemPowerStatus", wt.BOOL, ct.POINTER(PowerStatus))
    system_times = api("GetSystemTimes", wt.BOOL, *(ct.POINTER(wt.FILETIME),) * 3)
    invalid = ct.c_void_p(-1).value

    class Basic(ct.Structure):
        _fields_ = [("attrs", wt.DWORD), ("times", wt.FILETIME * 3), ("volume", wt.DWORD),
                    ("size_hi", wt.DWORD), ("size_lo", wt.DWORD), ("links", wt.DWORD),
                    ("id_hi", wt.DWORD), ("id_lo", wt.DWORD)]

    class Standard(ct.Structure):
        _fields_ = [("allocated", ct.c_longlong), ("length", ct.c_longlong),
                    ("links", wt.DWORD), ("pending", ct.c_ubyte), ("directory", ct.c_ubyte)]

    class Compression(ct.Structure):
        _fields_ = [("size", ct.c_longlong), ("format", wt.WORD), ("details", ct.c_byte * 6)]


def _event_name(directory):
    key = os.path.normcase(os.path.abspath(directory)).encode("utf-16le")
    return "Local\\WasteWatcher.stop." + hashlib.sha256(key).hexdigest()


class _WindowsStop:
    """Manual-reset event shared by the monitor and its scan thread."""
    def __init__(self, handle):
        self.handle = handle

    def set(self):
        if not set_event(self.handle):
            raise ct.WinError(ct.get_last_error())

    def is_set(self):
        return self.wait(0)

    def wait(self, seconds):
        status = wait_one(self.handle, int(seconds * 1000))
        if status == 0xFFFFFFFF:
            raise ct.WinError(ct.get_last_error())
        return status == 0


@contextmanager
def monitor_stop(directory):
    """Keep stop available even before SQLite opens or while a writer holds it."""
    if os.name != "nt":
        yield threading.Event()
        return
    ct.set_last_error(0)
    handle = create_event(None, True, False, _event_name(directory))
    if not handle:
        raise ct.WinError(ct.get_last_error())
    try:
        if ct.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            raise FileExistsError("Фоновый наблюдатель уже запущен или ожидает хранилище.")
        yield _WindowsStop(handle)
    finally:
        close(handle)


def monitor_running(directory):
    if os.name != "nt":
        return False
    handle = open_event(0x00100000, False, _event_name(directory))  # SYNCHRONIZE
    if not handle:
        return False
    close(handle)
    return True


def signal_monitor(directory):
    if os.name != "nt" or directory is None:
        return False
    handle = open_event(2, False, _event_name(directory))  # EVENT_MODIFY_STATE
    if not handle:
        return False
    try:
        return bool(set_event(handle))
    finally:
        close(handle)


def load_sample(*, maximum_on_ac=False):
    """Счётчики простоя и общего времени CPU, а также признак питания от сети."""
    if os.name != "nt":
        return None
    power = PowerStatus()
    if not power_status(ct.byref(power)):
        return None
    # На стационарных ПК состояние сети иногда неизвестно при явном отсутствии батареи.
    mains = power.ac == 1 or (power.battery & 0xff) == 128
    if power.saver and not (mains and maximum_on_ac):
        return None
    if not mains and (power.ac != 0 or not 25 < power.percent <= 100):
        return None
    idle, kernel_time, user = wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
    if not system_times(ct.byref(idle), ct.byref(kernel_time), ct.byref(user)):
        return None

    def ticks(value):
        return value.dwHighDateTime << 32 | value.dwLowDateTime

    # В GetSystemTimes простой уже входит в kernel_time.
    return ticks(idle), ticks(kernel_time) + ticks(user), mains


@contextmanager
def background_priority():
    thread = current_thread() if os.name == "nt" else None
    lowered = thread and set_thread_priority(thread, 0x00010000)  # THREAD_MODE_BACKGROUND_BEGIN
    if thread and not lowered:
        logging.getLogger("wastewatcher").warning("background priority unavailable winerror=%d", ct.get_last_error())
    try:
        yield
    finally:
        if lowered and not set_thread_priority(thread, 0x00020000):  # THREAD_MODE_BACKGROUND_END
            logging.getLogger("wastewatcher").warning("restore priority failed winerror=%d", ct.get_last_error())


def native_path(path):
    return "\\\\?\\" + os.fspath(path)


def listed_attributes(path):
    data = wt.WIN32_FIND_DATAW()
    handle = find_first(native_path(path), ct.byref(data))
    if handle == invalid:
        raise ct.WinError(ct.get_last_error())
    try:
        return data.dwFileAttributes
    finally:
        find_close(handle)


def file_measure(path, info):
    """Return lengths and (volume-local file ID, link count) from one handle."""
    if os.name != "nt":
        return info.st_size, info.st_blocks * 512, (info.st_ino, info.st_nlink)
    # FILE_READ_ATTRIBUTES, share read/write/delete, OPEN_EXISTING,
    # FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_OPEN_NO_RECALL.
    handle = create(native_path(path), 0x80, 7, None, 3, 0x00200000 | 0x00100000, None)
    if handle == invalid:
        raise ct.WinError(ct.get_last_error())
    try:
        basic, standard = Basic(), Standard()
        if not by_handle(handle, ct.byref(basic)):
            raise ct.WinError(ct.get_last_error())
        # The enumeration already excluded RECALL_ON_OPEN. On the handle
        # the same bit denotes extended attributes and is safe to retain.
        if basic.attrs & (stat.FILE_ATTRIBUTE_DIRECTORY | INDIRECT_FLAGS):
            raise ChangedFile("файл изменился во время обхода")
        if not extended(handle, 1, ct.byref(standard), ct.sizeof(standard)):
            raise ct.WinError(ct.get_last_error())
        allocated = standard.allocated
        if basic.attrs & (0x200 | 0x800):  # Sparse or compressed data
            comp = Compression()
            if not extended(handle, 8, ct.byref(comp), ct.sizeof(comp)):
                raise ct.WinError(ct.get_last_error())
            allocated = comp.size
        return standard.length, allocated, ((basic.id_hi << 32) | basic.id_lo, standard.links)
    finally:
        close(handle)


def volume_space(root):
    """Total and free bytes from the same observation."""
    if os.name != "nt":
        stats = os.statvfs(root)
        return stats.f_blocks * stats.f_frsize, stats.f_bfree * stats.f_frsize
    total, free = ct.c_ulonglong(), ct.c_ulonglong()
    if not disk_space(str(root), None, ct.byref(total), ct.byref(free)):
        raise ct.WinError(ct.get_last_error())
    return total.value, free.value


def space(root):
    return volume_space(root)[1]


class ChangeSignal:
    """Hints only. Measurement remains authoritative when notifications are lost."""
    def __init__(self, root):
        self.handle = None
        if os.name == "nt" and root != Path(root.anchor):
            handle = change_start(native_path(root), True, 1 | 2 | 8)
            if handle != invalid:
                self.handle = handle

    def changed(self):
        if self.handle is None or wait_one(self.handle, 0) != 0:
            return False
        if not change_next(self.handle):
            self.close()
        return True

    def close(self):
        if self.handle is not None:
            change_close(self.handle)
            self.handle = None
