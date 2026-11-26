"""Black-box Windows checks against dist/WasteWatcher.exe, using a disposable profile."""
import ctypes as ct
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from ctypes import wintypes as wt
from pathlib import Path


def until(probe, label, seconds=25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(.08)
    raise TimeoutError(label)


user = ct.WinDLL("user32", use_last_error=True)
kernel = ct.WinDLL("kernel32", use_last_error=True)
enum_proc = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user.EnumWindows.argtypes = [enum_proc, wt.LPARAM]
user.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
user.GetWindow.argtypes = [wt.HWND, wt.UINT]
user.GetWindow.restype = wt.HWND
user.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
kernel.OpenProcess.restype = wt.HANDLE
kernel.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD)]
kernel.CloseHandle.argtypes = [wt.HANDLE]


def app_window(exe, title):
    matches = []
    @enum_proc
    def check(hwnd, _):
        text = ct.create_unicode_buffer(256)
        user.GetWindowTextW(hwnd, text, 256)
        if text.value != title:
            return True
        pid = wt.DWORD()
        user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        handle = kernel.OpenProcess(0x1000, False, pid.value)
        if handle:
            try:
                length = wt.DWORD(32768)
                image = ct.create_unicode_buffer(length.value)
                if kernel.QueryFullProcessImageNameW(handle, 0, image, ct.byref(length)) and Path(image.value) == exe:
                    matches.append(hwnd)
            finally:
                kernel.CloseHandle(handle)
        return True
    user.EnumWindows(check, 0)
    return next(iter(matches), None)


def press(hwnd, vk):
    client = user.GetWindow(hwnd, 5) or hwnd  # Tk client inside its native wrapper.
    user.PostMessageW(client, 0x07, 0, 0)  # WM_SETFOCUS for this test window only.
    scan = user.MapVirtualKeyW(vk, 0) << 16
    user.PostMessageW(client, 0x100, vk, scan | 1)
    user.PostMessageW(client, 0x101, vk, scan | 0xC0000001)


def main():
    project = Path(__file__).resolve().parents[1]
    scratch = project / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        base = Path(directory)
        portable = base / "Переносимая версия"
        portable.mkdir()
        exe = portable / "WasteWatcher.exe"
        shutil.copyfile(project / "dist" / exe.name, exe)
        local, runtime, target = (base / p for p in ("Профиль", "Временные файлы", "Тестовый диск"))
        for folder in (local, runtime, target):
            folder.mkdir()
        env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("PYTHON","_PYI","TCL_","TK_","VIRTUAL_ENV"))}
        env.update(LOCALAPPDATA=str(local), TEMP=str(runtime), TMP=str(runtime), PATH=str(Path(os.environ["SystemRoot"])/"System32"))
        def start(*args):
            return subprocess.Popen([str(exe), *map(str,args)], cwd=base, env=env)
        chooser = "WasteWatcher · хранилище"
        title = "WasteWatcher · история диска"
        selected_parent = base / "Отдельная история"
        selected_parent.mkdir()
        data = selected_parent / ".wastewatcher"
        dbpath = data / "history.sqlite3"
        def sql(query):
            with sqlite3.connect(dbpath.as_uri()+"?mode=ro", uri=True) as con:
                row = con.execute(query).fetchone()
            con.close()
            return row[0] if row else None
        gui = start(target)
        try:
            hwnd = until(lambda: app_window(exe, chooser), "first-run storage dialog")
            user.PostMessageW(hwnd, 0x10, 0, 0)
            assert gui.wait(15) == 0 and not data.exists()
            gui = start(target)
            hwnd = until(lambda: app_window(exe, chooser), "storage selection")
            time.sleep(.35)
            client = user.GetWindow(hwnd, 5)
            user.PostMessageW(client, 0x07, 0, 0)
            for char in str(selected_parent):
                user.PostMessageW(client, 0x102, ord(char), 1)
            press(hwnd, 0x0D)
            hwnd = until(lambda: app_window(exe, title), "main window after selecting storage")
            assert Path(json.loads((local/"WasteWatcher.Settings"/"location.json").read_text("utf-8"))["directory"]) == data
            fixture = target/"sample.bin"
            fixture.write_bytes(b"a"*8192)
            time.sleep(.4)
            press(hwnd, 0x74)  # F5: manual snapshot
            until(lambda: sql("SELECT COUNT(*) FROM snaps")==1, "manual GUI capture")
            press(hwnd, 0x77)  # F8: independent background monitor
            until(lambda: sql("SELECT COUNT(*) FROM snaps")>=2, "background snapshot")
            user.PostMessageW(hwnd, 0x10, 0, 0)
            assert gui.wait(15) == 0
            previous = sql("SELECT beat FROM monitor")
            until(lambda: (sql("SELECT beat FROM monitor") or 0)>previous, "monitor survives GUI exit")
            assert start("--stop").wait(15) == 0
            until(lambda: not sql("SELECT COUNT(*) FROM monitor"), "monitor stops")
            # Move only the program. The remembered history stays in the chosen directory.
            newdir = base / "Копия программы"
            newdir.mkdir()
            exe = Path(shutil.copyfile(exe, newdir/exe.name))
            with fixture.open("ab") as stream:
                stream.write(b"b"*65536)
            assert start("--scan", target).wait(20) == 0
            assert sql("SELECT COUNT(*) FROM snaps")==3
            gui = start(target)
            hwnd = until(lambda: app_window(exe, title), "reopened GUI using saved location")
            press(hwnd, 0x70)  # F1: offline help
            guide = until(lambda: app_window(exe, "WasteWatcher · как пользоваться"), "built-in help")
            user.PostMessageW(guide, 0x10, 0, 0)
            until(lambda: not app_window(exe, "WasteWatcher · как пользоваться"), "help closes")
            user.PostMessageW(hwnd, 0x10, 0, 0)
            assert gui.wait(15) == 0
            foreign = base / "foreign"
            foreign.mkdir()
            protected = foreign / "history.sqlite3"
            protected.write_bytes(b"owned by user")
            assert start("--scan", "--data-dir", foreign, target).wait(15) != 0
            assert protected.read_bytes() == b"owned by user"
            # Run the same arguments that the current-user login registration writes.
            # Keep the real delay and leave Windows startup settings untouched.
            samples_before_login = sql("SELECT COUNT(*) FROM samples")
            started = time.monotonic()
            observer = start("--watch", target, "--after-login")
            until(lambda: sql("SELECT COUNT(*) FROM monitor"), "login observer starts")
            until(lambda: sql("SELECT COUNT(*) FROM samples") > samples_before_login and
                          sql("SELECT note FROM monitor_note") == "первый обход через 2 минуты после запуска",
                  "login warm-up")
            assert sql("SELECT COUNT(*) FROM snaps") == 3
            until(lambda: sql("SELECT COUNT(*) FROM snaps") == 4, "delayed login scan", seconds=165)
            delay = time.monotonic() - started
            assert delay >= 120
            assert start("--stop").wait(15) == 0 and observer.wait(15) == 0
            assert sql("PRAGMA integrity_check") == "ok"
            until(lambda: not any(runtime.glob("_MEI*")), "runtime cleanup")
            print(f"Portable EXE passed: first run, cancellation, GUI scan, detached monitor, stop, relocation, offline help, foreign-data protection, login delay {delay:.1f}s and database integrity.")
        except Exception:
            for log in data.glob("*.log"):
                print(log.name, log.read_text(encoding="utf-8")[-1200:])
            raise
        finally:
            if dbpath.exists() and sql("SELECT COUNT(*) FROM monitor"):
                start("--stop").wait(15)
            for caption in (chooser,title):
                hwnd = app_window(exe, caption)
                if hwnd:
                    user.PostMessageW(hwnd, 0x10, 0, 0)
            if gui.poll() is None:
                gui.wait(15)


if __name__ == "__main__":
    main()
