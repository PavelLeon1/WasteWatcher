import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .history import Busy, PROJECT, exclusive, prepare, setup_log
from .platform_io import ChangeSignal, background_priority, checked_directory, checked_root, monitor_stop, space
from .recovery import error_code, log_failure, retry, transient
from .scanning import BackgroundPace, Cancelled, MIB
from .storage import history_location, open_location, settings_dir

LOG = logging.getLogger("wastewatcher")
POLL_SECONDS = 60
FULL_INTERVAL = 3600
MIN_SCAN_INTERVAL = 300
DROP = 512 * MIB
LOGIN_DELAY = 120


def due(now, last, baseline, free, changed):
    elapsed = now - last
    return elapsed >= FULL_INTERVAL or (elapsed >= MIN_SCAN_INTERVAL and (baseline - free >= DROP or changed))


def background_capture(history, root, stop):
    started, cpu = time.monotonic(), time.thread_time()
    try:
        with background_priority():
            return history.capture(root, stop.is_set, pace=BackgroundPace(stop), stop=stop)
    finally:
        LOG.info("background capture elapsed_s=%.2f worker_cpu_s=%.2f",
                 time.monotonic() - started, time.thread_time() - cpu)


def run_watch(path, override, *, login=False, verbose=False):
    # A missing data drive cannot host the log that explains the failure.
    try:
        folder = settings_dir()
        prepare(folder)
        setup_log(folder, "startup")
    except (ValueError, OSError):
        # Explicit --data-dir must still work without writable preferences.
        if override is None:
            raise
    stage = "settings"
    try:
        directory, existing = history_location(override)
        if directory is None:
            raise ValueError("Сначала выберите папку истории WasteWatcher.")
        stage = "startup"
        with monitor_stop(directory) as stop:
            def open_store():
                return open_location(directory, existing, timeout=1)

            history = retry(stop, "storage", open_store, startup=True)
            setup_log(history.directory, "monitor", verbose)
            stage = "monitor"
            monitor(history, path, stop, login=login)
    except Cancelled:
        LOG.info("stop requested stage=%s", stage)
    except Exception as exc:
        LOG.error("observer failed stage=%s error=%s code=%s", stage, type(exc).__name__, error_code(exc))
        raise


def monitor(history, path, shutdown=None, *, login=False):
    stop = shutdown or threading.Event()
    try:
        _monitor(history, path, stop, login)
    except Cancelled:
        LOG.info("monitor stopped during retry")


def _monitor(history, path, stop, login):
    root = checked_root(path)
    if root.is_relative_to(history.directory):
        raise ValueError("Выбран служебный каталог.")

    def register():
        with history.connection() as db:
            db.execute("INSERT OR REPLACE INTO monitor VALUES(1,?,?,0)", (str(root), time.time()))
            db.execute("DELETE FROM monitor_note")

    def heartbeat():
        with history.connection() as db:
            db.execute("UPDATE monitor SET beat=? WHERE id=1", (time.time(),))

    def note(message):
        retry(stop, "note", history.note, message)

    with exclusive(history.directory / "monitor.lock"):
        retry(stop, "register", register)
        # Own SQLite writes must not trigger a new directory measurement.
        signal = None
        worker = ThreadPoolExecutor(max_workers=1)
        job = None
        try:
            if not history.directory.is_relative_to(root):
                signal = ChangeSignal(root)
            last, next_poll, baseline, volume = -float("inf"), 0, 0, None
            next_heartbeat = 0
            scan_after = time.monotonic() + (LOGIN_DELAY if login else 0)
            if login:
                note("первый обход через 2 минуты после запуска")
            changed = False
            LOG.info("monitor started poll=%d interval=%d drop=%d", POLL_SECONDS, FULL_INTERVAL, DROP)
            while not stop.is_set():
                if retry(stop, "state", history.monitor_state)[2]:
                    break
                now = time.monotonic()
                if job and job.done():
                    try:
                        baseline = job.result().free
                        last = now
                    except (Busy, Cancelled) as exc:
                        LOG.info("scan deferred: %s", type(exc).__name__)
                        note("замер отложен")
                        scan_after, last = now + POLL_SECONDS, -float("inf")
                    except Exception as exc:
                        log_failure("background_scan", exc)
                        note(f"ошибка замера ({type(exc).__name__}), повтор через 5 мин")
                        scan_after, last = now + MIN_SCAN_INTERVAL, -float("inf")
                    else:
                        note("снимок готов")
                    job = None
                if signal and signal.changed():
                    changed = True
                if now >= next_poll:
                    next_poll = now + POLL_SECONDS
                    try:
                        _, root_info = checked_directory(root)
                        current = str(root_info.st_dev)
                        free = space(root)
                    except (OSError, ValueError) as exc:
                        log_failure("volume", exc)
                        note("том недоступен")
                    else:
                        if current != volume:
                            last = -float("inf")
                            volume = current
                        retry(stop, "sample", history.sample, root, volume, time.time(), free)
                        if job is None and now >= scan_after and due(now, last, baseline, free, changed):
                            last, changed, baseline = now, False, free
                            note("сканирование")
                            job = worker.submit(background_capture, history, root, stop)
                if now >= next_heartbeat:
                    retry(stop, "heartbeat", heartbeat)
                    next_heartbeat = time.monotonic() + 12
                stop.wait(3)
        finally:
            stop.set()
            worker.shutdown(wait=True)
            if signal:
                signal.close()
            try:
                with history.connection() as db:
                    db.execute("DELETE FROM monitor WHERE id=1")
            except sqlite3.OperationalError as exc:
                if not transient(exc, False):
                    raise
                LOG.warning("cleanup skipped stage=unregister code=%s", error_code(exc))
        LOG.info("monitor stopped")


def command(root, directory=None):
    python = Path(sys.executable)
    if getattr(sys, "frozen", False):
        args = [str(python)]
    else:
        if os.name == "nt":
            python = python.with_name("pythonw.exe")
        args = [str(python), str(PROJECT / "analyzer.py")]
    if directory is not None:
        args.extend(["--data-dir", str(directory)])
    return [*args, "--watch", str(root)]


def start_background(root, directory=None):
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1") if getattr(sys, "frozen", False) else None
    return subprocess.Popen(command(root, directory), cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "WasteWatcher"


def startup_value():
    if os.name != "nt":
        return ""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, VALUE_NAME)[0]
    except FileNotFoundError:
        return ""


def startup_commands(root, directory=None):
    args = command(root, directory)
    # Recognise registrations written before the login delay was added.
    return subprocess.list2cmdline([*args, "--after-login"]), subprocess.list2cmdline(args)


def set_startup(root, enabled, directory=None):
    import winreg
    value, legacy = startup_commands(root, directory)
    old = startup_value()
    # Never replace another installation's entry or silently change its scope.
    if old and old not in (value, legacy):
        raise ValueError("Автозапуск уже настроен для другой папки или копии WasteWatcher.")
    if enabled and not old:
        if len(value) > 260:
            raise ValueError("Путь слишком длинный для автозагрузки Windows.")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, value)
    elif not enabled and old:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
