import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from .drops import DROP, DropWindow
from .history import Busy, PROJECT, exclusive, prepare, setup_log
from .platform_io import ChangeSignal, background_priority, checked_directory, monitor_stop, space
from .recovery import error_code, log_failure, offline, retry, storage_full
from .scanning import BackgroundPace, Cancelled
from .storage import history_location, open_location, remembered, settings_dir

LOG = logging.getLogger("wastewatcher")
POLL_SECONDS = 60
FULL_INTERVAL = 3600
MIN_SCAN_INTERVAL = 300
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


def run_watch(path, override, *, login=False, verbose=False, require_existing=False):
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
        existing = existing or require_existing
        if override is not None and not existing:
            # A formerly registered --data-dir may name the remembered folder.
            try:
                existing = remembered() == directory
            except (OSError, ValueError):
                pass  # An explicit independent destination does not depend on settings.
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
    # Register first so the observer can be stopped while waiting for its target.
    # checked_directory below still validates every component before any scan.
    root = Path(os.path.abspath(path))
    if root.is_relative_to(history.directory):
        raise ValueError("Выбран служебный каталог.")

    def register():
        with history.connection() as db:
            db.execute("INSERT OR REPLACE INTO monitor VALUES(1,?,?,0)", (str(root), time.time()))
            db.execute("DELETE FROM monitor_note")

    def heartbeat():
        with history.connection() as db:
            db.execute("UPDATE monitor SET beat=? WHERE id=1", (time.time(),))

    def store(stage, operation, *args):
        return retry(stop, stage, operation, *args, recover_storage=True, reopen_once=True)

    def note(message):
        try:
            store("note", history.note, message)
        except (sqlite3.DatabaseError, OSError) as exc:
            if not storage_full(exc):
                raise
            # The observer is alive even if SQLite has no room for its note.
            LOG.warning("note unavailable stage=capacity code=%s", error_code(exc))

    def register_when_writable():
        while not stop.is_set():
            try:
                store("register", register)
                return
            except (sqlite3.DatabaseError, OSError) as exc:
                if not storage_full(exc):
                    raise
                log_failure("register", exc)
                stop.wait(POLL_SECONDS)
        raise Cancelled()

    with ExitStack() as locks:
        store("lock", lambda: locks.enter_context(exclusive(history.directory / "monitor.lock")))
        register_when_writable()
        worker = ThreadPoolExecutor(max_workers=1)
        signal, job = None, None
        volume = None
        drops = DropWindow()
        pending_drop = None
        last, next_poll, baseline = -float("inf"), 0, 0
        next_heartbeat = 0
        target_delay = 1
        target_offline = False
        next_target_log = 0
        scan_after = time.monotonic() + (LOGIN_DELAY if login else 0)
        changed = False
        try:
            if login:
                note("первый обход через 2 минуты после запуска")
            LOG.info("monitor started poll=%d interval=%d drop=%d", POLL_SECONDS, FULL_INTERVAL, DROP)
            while not stop.is_set():
                state = store("state", history.monitor_state)
                if state is None:
                    # An interrupted storage operation may have rolled back
                    # the registration. Do not mistake it for a stop signal.
                    register_when_writable()
                elif state[2]:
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
                    except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                        if isinstance(exc, sqlite3.DatabaseError) and not storage_full(exc):
                            raise
                        log_failure("background_scan", exc)
                        if storage_full(exc):
                            note("хранилище заполнено, повтор при следующем опросе")
                        else:
                            note("ошибка замера, повтор через 5 мин")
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
                        current = (root_info.st_dev, root_info.st_ino)
                        free = space(root)
                    except OSError as exc:
                        if not offline(exc):
                            raise
                        if now >= next_target_log:
                            log_failure("volume", exc)
                            next_target_log = now + 300
                        if not target_offline:
                            note("том недоступен, ожидается подключение")
                            target_offline = True
                        if signal:
                            signal.close()
                            signal = None
                        volume, changed = None, False
                        next_poll = now + target_delay
                        target_delay = min(target_delay * 2, 60, POLL_SECONDS)
                    else:
                        if current != volume:
                            if target_offline:
                                LOG.info("recovered stage=volume")
                                note("том подключён")
                                target_offline, next_target_log = False, 0
                            if signal:
                                signal.close()
                            # Own SQLite writes must not trigger folder notifications.
                            signal = None if history.directory.is_relative_to(root) else ChangeSignal(root)
                            last, changed = -float("inf"), False
                            volume = current
                            drops = DropWindow()
                            pending_drop = None
                        target_delay = 1
                        new_drop, returned = drops.observe(now, free)
                        if new_drop:
                            LOG.info("space drop bytes=%d interval_s=%.1f scanning=%d",
                                     new_drop.loss, now - new_drop.start, job is not None)
                            if job is None:
                                pending_drop = new_drop
                        if returned:
                            LOG.info("space recovered loss_bytes=%d elapsed_s=%.1f",
                                     returned.loss, now - returned.detected)
                        if pending_drop is not drops.active:
                            pending_drop = None
                        try:
                            store("sample", history.sample, root, str(current[0]), time.time(), free)
                        except (sqlite3.DatabaseError, OSError) as exc:
                            if not storage_full(exc):
                                raise
                            log_failure("sample", exc)
                            note("хранилище заполнено, повтор при следующем опросе")
                            # A new snapshot can free space that a sample alone cannot.
                        rapid = pending_drop is not None and pending_drop.before - free >= DROP
                        if job is None and now >= scan_after and due(now, last, baseline, free, changed or rapid):
                            if rapid:
                                LOG.info("scan triggered by rapid drop bytes=%d", pending_drop.before - free)
                            pending_drop = None
                            last, changed, baseline = now, False, free
                            note("сканирование")
                            job = worker.submit(background_capture, history, root, stop)
                if now >= next_heartbeat:
                    try:
                        store("heartbeat", heartbeat)
                    except (sqlite3.DatabaseError, OSError) as exc:
                        if not storage_full(exc):
                            raise
                        log_failure("heartbeat", exc)
                    next_heartbeat = time.monotonic() + 12
                stop.wait(max(.05, min(3, next_poll - time.monotonic())))
        finally:
            stop.set()
            worker.shutdown(wait=True)
            if signal:
                signal.close()
            try:
                with history.connection() as db:
                    db.execute("DELETE FROM monitor WHERE id=1")
                    db.execute("DELETE FROM monitor_note WHERE id=1")
            except (OSError, ValueError, sqlite3.DatabaseError) as exc:
                # Best effort: offline cleanup cannot reach the original DB.
                # Never mask the initiating exception (e.g. corruption).
                LOG.warning("cleanup skipped stage=unregister error=%s code=%s", type(exc).__name__, error_code(exc))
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
    args = command(root, directory)
    if directory is not None:
        args.append("--existing-history")
    return subprocess.Popen(args, cwd=PROJECT, env=env, stdin=subprocess.DEVNULL,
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
