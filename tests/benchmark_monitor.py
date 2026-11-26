"""Repeated background scans in one process with an accelerated test schedule (Windows)."""
import ctypes
import json
import sqlite3
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch

from watcher.history import History, PROJECT
from watcher.monitor import monitor


class MemoryCounters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (field, ctypes.c_size_t) for field in (
            "peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
            "pagefile", "peak_pagefile", "private")]


def counters():
    current = wintypes.HANDLE(-1)
    memory = MemoryCounters()
    memory.cb = ctypes.sizeof(memory)
    handles = wintypes.DWORD()
    if not ctypes.windll.psapi.GetProcessMemoryInfo(current, ctypes.byref(memory), memory.cb):
        raise ctypes.WinError()
    if not ctypes.windll.kernel32.GetProcessHandleCount(current, ctypes.byref(handles)):
        raise ctypes.WinError()
    return dict(private_mib=round(memory.private / 2**20, 2), ws_mib=round(memory.ws / 2**20, 2),
                handles=handles.value, threads=threading.active_count())


class TestClockEvent(threading.Event):
    def wait(self, timeout=None):
        # Speed up the monitor loop only. Keep the scanner's real CPU pacing.
        return super().wait(.025 if timeout == 3 else timeout)


def main():
    scratch = PROJECT / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
        base = Path(folder)
        root = base / "disk"
        root.mkdir()
        for i in range(60):
            part = root / str(i)
            part.mkdir()
            for j in range(10):
                (part / str(j)).write_bytes(b"test")
        history = History(base / "data")
        stop = TestClockEvent()
        measurements = []
        note = history.note

        def record(message):
            note(message)
            if message == "снимок готов":
                measurements.append(counters())
                if len(measurements) == 200:
                    stop.set()
            if message.startswith("ошибка"):
                raise RuntimeError(message)

        started = time.monotonic()
        with patch.object(history, "note", record), patch("watcher.monitor.FULL_INTERVAL", .1), \
             patch("watcher.monitor.POLL_SECONDS", .05):
            monitor(history, root, stop)
        with sqlite3.connect(history.path) as db:
            integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
            count = db.execute("SELECT count(*) FROM snaps").fetchone()[0]
        db.close()
        assert integrity == "ok" and count == len(measurements) == 200
        print(json.dumps(dict(seconds=round(time.monotonic()-started, 2), snapshots=count,
                              integrity=integrity, checkpoints={i: measurements[i-1] for i in (1,10,50,100,150,200)},
                              db_bytes=history.path.stat().st_size)))


if __name__ == "__main__":
    main()
