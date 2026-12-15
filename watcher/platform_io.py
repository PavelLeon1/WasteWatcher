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
INDIRECT_FLAGS = 0x1000 | 0x400 | 0x400000  # offline, reparse, recall on data


def indirect(info, *, path=None):
    """DirEntry attributes by default. Supply the path for lstat metadata."""
    flags = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or flags & INDIRECT_FLAGS:
        return True
    if not flags & RECALL_ON_OPEN:
        return False
    if path is None or os.name != "nt" or not path.name:
        return True
    # Confirm ambiguous lstat results with directory enumeration. This also
    # covers a user-selected root that never passed through os.scandir.
    listed = listed_attributes(path)
    return bool(listed & (INDIRECT_FLAGS | RECALL_ON_OPEN) or (listed ^ flags) & 0x10)


def checked_root(path):
    return checked_directory(path)[0]


def checked_directory(path):
    """Return the validated path and the leaf metadata from this check only."""
    root = Path(os.path.abspath(path))
    if os.name == "nt" and (root.drive.startswith("\\") or len(root.drive) != 2):
        raise ValueError("Выберите каталог на локальном диске.")
    if os.name == "nt" and drive_type(root.anchor) == 4:  # DRIVE_REMOTE
        raise ValueError("Сетевые диски исключены из локального наблюдения.")
    for part in (*reversed(root.parents), root):
        info = part.lstat()
        if indirect(info, path=part) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Путь проходит через ссылку, облачный объект или файл: {part}")
    return root, info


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
    return "\\\\?\\" + str(path)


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
        if basic.attrs & (0x10 | INDIRECT_FLAGS):
            raise OSError("Объект изменился во время обхода")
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


def space(root):
    if os.name != "nt":
        stats = os.statvfs(root)
        return stats.f_bfree * stats.f_frsize
    free = ct.c_ulonglong()
    if not disk_space(str(root), None, None, ct.byref(free)):
        raise ct.WinError(ct.get_last_error())
    return free.value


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
