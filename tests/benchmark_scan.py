"""Repeatable metadata scan benchmark, exclusively on generated project fixtures."""
import ctypes
import json
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

from watcher.history import History, PROJECT
from watcher.monitor import background_capture


def peak_working_set():
    class Counters(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                    ("peak", ctypes.c_size_t), ("other", ctypes.c_size_t * 7)]
    info = Counters()
    info.size = ctypes.sizeof(info)
    get_memory = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    get_memory.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not get_memory(wintypes.HANDLE(-1), ctypes.byref(info), info.size):
        raise ctypes.WinError(ctypes.get_last_error())
    return info.peak


def main():
    scratch = PROJECT / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        base = Path(directory)
        db = History(base / "state")
        root = base / "test-volume"
        root.mkdir()
        for group in range(100):
            folder = root / f"folder-{group}"
            folder.mkdir()
            for number in range(50):
                (folder / f"item-{number}.txt").write_bytes(b"x" * 80)
        for mode in ("manual", "background"):
            started, cpu = time.perf_counter(), time.process_time()
            snap = db.capture(root) if mode == "manual" else background_capture(db, root, threading.Event())
            elapsed = time.perf_counter() - started
            print(json.dumps({"mode": mode, "files": sum(x[2] for x in snap.folders.values()), "folders": len(snap.folders),
                              "elapsed_s": round(elapsed, 2), "cpu_fraction_one_core": round((time.process_time()-cpu)/elapsed, 3),
                              "peak_working_set_mib": round(peak_working_set() / 2**20, 1),
                              "db_bytes": db.path.stat().st_size, "holes": len(snap.holes)}))


if __name__ == "__main__":
    main()
