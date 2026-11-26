"""Read-only filesystem measurements. No file contents or volume handles."""
import ctypes as ct
import logging
import os
import stat
from contextlib import contextmanager
from pathlib import Path


def indirect(info):
    flags = getattr(info, "st_file_attributes", 0)
    # Offline, reparse point, recall on open or data access.
    return stat.S_ISLNK(info.st_mode) or bool(flags & (0x1000 | 0x400 | 0x40000 | 0x400000))


def checked_root(path):
    root = Path(os.path.abspath(path))
    if os.name == "nt" and (root.drive.startswith("\\") or len(root.drive) != 2):
        raise ValueError("Выберите каталог на локальном диске.")
    if os.name == "nt" and drive_type(root.anchor) == 4:  # DRIVE_REMOTE
        raise ValueError("Сетевые диски исключены из локального наблюдения.")
    for part in (*reversed(root.parents), root):
        info = part.lstat()
        if indirect(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Путь проходит через ссылку, облачный объект или файл: {part}")
    return root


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
    by_handle = api("GetFileInformationByHandle", wt.BOOL, wt.HANDLE, wt.LPVOID)
    extended = api("GetFileInformationByHandleEx", wt.BOOL, wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD)
    disk_space = api("GetDiskFreeSpaceExW", wt.BOOL, wt.LPCWSTR, wt.LPVOID, wt.LPVOID, wt.LPVOID)
    drive_type = api("GetDriveTypeW", wt.UINT, wt.LPCWSTR)
    change_start = api("FindFirstChangeNotificationW", wt.HANDLE, wt.LPCWSTR, wt.BOOL, wt.DWORD)
    change_next = api("FindNextChangeNotification", wt.BOOL, wt.HANDLE)
    change_close = api("FindCloseChangeNotification", wt.BOOL, wt.HANDLE)
    wait_one = api("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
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


def file_measure(path, info):
    """Return logical bytes, allocated bytes and identity for multiply linked files."""
    if os.name != "nt":
        identity = (info.st_dev, info.st_ino) if info.st_nlink > 1 else None
        return info.st_size, info.st_blocks * 512, identity
    # FILE_READ_ATTRIBUTES, share read/write/delete, OPEN_EXISTING,
    # FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_OPEN_NO_RECALL.
    handle = create(native_path(path), 0x80, 7, None, 3, 0x00200000 | 0x00100000, None)
    if handle == invalid:
        raise ct.WinError(ct.get_last_error())
    try:
        basic, standard = Basic(), Standard()
        if not by_handle(handle, ct.byref(basic)):
            raise ct.WinError(ct.get_last_error())
        if basic.attrs & (0x10 | 0x400 | 0x1000 | 0x40000 | 0x400000):
            raise OSError("Объект изменился во время обхода")
        if not extended(handle, 1, ct.byref(standard), ct.sizeof(standard)):
            raise ct.WinError(ct.get_last_error())
        allocated = standard.allocated
        if basic.attrs & (0x200 | 0x800):  # Sparse or compressed data
            comp = Compression()
            if not extended(handle, 8, ct.byref(comp), ct.sizeof(comp)):
                raise ct.WinError(ct.get_last_error())
            allocated = comp.size
        identity = (basic.volume, basic.id_hi, basic.id_lo) if basic.links > 1 else None
        return standard.length, allocated, identity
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
