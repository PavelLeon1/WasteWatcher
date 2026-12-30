import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from . import resources, usn
from .drops import DROP, Drop, DropWindow
from .history import Busy, INTERVALS, PROJECT, exclusive, prepare, setup_log
from .platform_io import ChangeSignal, background_priority, checked_directory, monitor_stop, space
from .recovery import error_code, log_failure, retry, storage_full
from .scanning import BackgroundPace, Cancelled, MemoryPressure
from .storage import history_location, open_location, remembered, settings_dir

LOG = logging.getLogger("wastewatcher")
POLL_SECONDS = 60
FULL_INTERVAL = 3600
MIN_SCAN_INTERVAL = 300
LOGIN_DELAY = 120
MEMORY_WAIT = "обход отложен до восстановления доступной памяти"


def due(now, last, baseline, free, changed, interval=None):
    elapsed = now - last
    return elapsed >= (interval or FULL_INTERVAL) or (elapsed >= MIN_SCAN_INTERVAL and (baseline - free >= DROP or changed))


def background_capture(history, root, stop, expected=None, cache=None, speed="auto"):
    started, cpu = time.monotonic(), time.thread_time()
    try:
        with background_priority():
            LOG.info("background speed=%s", speed)
            return history.capture(root, stop.is_set, pace=BackgroundPace(stop, speed), stop=stop,
                                   expected_volume=expected, cache=cache)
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


def drive_root(value):
    """Дополнительная область может быть только корнем диска с буквой."""
    if (os.name != "nt" or not isinstance(value, str) or len(value) != 3
            or not ("A" <= value[0] <= "Z") or value[1:] != ":\\"):
        raise ValueError("Invalid drive")
    return Path(value)


class _ScanStop:
    """Отмена обхода отключённого диска не останавливает наблюдатель."""
    def __init__(self, shutdown):
        self.shutdown = shutdown
        self.removed = False

    def is_set(self):
        return self.removed or self.shutdown.is_set()

    def wait(self, seconds):
        return self.removed or self.shutdown.wait(seconds)


@dataclass
class _Target:
    root: Path
    expected: str | None = None
    identity: tuple | None = None
    signal: ChangeSignal | None = None
    drops: DropWindow = field(default_factory=DropWindow)
    pending: Drop | None = None
    last: float = -float("inf")
    baseline: int = 0
    poll_at: float = 0
    scan_after: float = 0
    retry_delay: float = 1
    log_at: float = 0
    unavailable: bool = False
    changed: bool = False
    queued: float | None = None
    cache: usn.Cache = field(default_factory=usn.Cache)

    def disconnect(self):
        self.cache = usn.Cache()
        if self.signal:
            self.signal.close()
        self.signal = self.identity = self.queued = None
        self.changed = False
        self.poll_at = 0

    def poll(self, history, now, interval, busy, store, note):
        if self.signal and self.signal.changed():
            self.changed = True
        if now < self.poll_at:
            return
        self.poll_at = now + POLL_SECONDS
        try:
            _, info = checked_directory(self.root)
            current = (info.st_dev, info.st_ino)
            if self.expected and str(info.st_dev) != self.expected:
                raise ValueError("Volume changed")
            free = space(self.root)
        except (OSError, ValueError) as exc:
            if now >= self.log_at:
                log_failure("volume", exc)
                self.log_at = now + 300
            if not self.unavailable:
                note(self, "том недоступен, ожидается подключение")
                self.unavailable = True
            self.disconnect()
            self.poll_at = now + self.retry_delay
            self.retry_delay = min(self.retry_delay * 2, 60, POLL_SECONDS)
            return
        if current != self.identity:
            if self.unavailable:
                LOG.info("recovered stage=volume")
                note(self, "том подключён")
                self.unavailable, self.log_at = False, 0
            if self.signal:
                self.signal.close()
            self.signal = None if history.directory.is_relative_to(self.root) else ChangeSignal(self.root)
            self.last, self.changed = -float("inf"), False
            self.identity = current
            self.drops = DropWindow()
            self.pending = None
        self.retry_delay = 1
        new_drop, returned = self.drops.observe(now, free)
        if new_drop:
            LOG.info("space drop bytes=%d interval_s=%.1f scanning=%d",
                     new_drop.loss, now - new_drop.start, busy)
            if not busy:
                self.pending = new_drop
        if returned:
            LOG.info("space recovered loss_bytes=%d elapsed_s=%.1f",
                     returned.loss, now - returned.detected)
        if self.pending is not self.drops.active:
            self.pending = None
        try:
            store("sample", history.sample, self.root, str(current[0]), time.time(), free)
        except (sqlite3.DatabaseError, OSError) as exc:
            if not storage_full(exc):
                raise
            log_failure("sample", exc)
            note(self, "хранилище заполнено, повтор при следующем опросе")
        rapid = self.pending is not None and self.pending.before - free >= DROP
        if not busy and self.queued is None and now >= self.scan_after and due(
                now, self.last, self.baseline, free, self.changed or rapid, interval):
            if rapid:
                LOG.info("scan triggered by rapid drop bytes=%d", self.pending.before - free)
            self.queued = now
            note(self, "в очереди")

    def complete(self, job, now, note, memory_gate):
        try:
            self.baseline = job.result().free
            self.last = now
        except MemoryPressure as exc:
            # Future хранит исключение. Освобождаем стек с незавершённым снимком
            # сразу, не дожидаясь очередного цикла сборки мусора.
            exc.__traceback__ = None
            self.cache.release_saved()
            self.queued = now
            memory_gate.defer(now)
            note(self, MEMORY_WAIT)
        except (Busy, Cancelled) as exc:
            LOG.info("scan deferred: %s", type(exc).__name__)
            note(self, "замер отложен")
            self.scan_after, self.last = now + POLL_SECONDS, -float("inf")
        except (OSError, sqlite3.DatabaseError, ValueError) as exc:
            if isinstance(exc, sqlite3.DatabaseError) and not storage_full(exc):
                raise
            log_failure("background_scan", exc)
            if storage_full(exc):
                note(self, "хранилище заполнено, повтор при следующем опросе")
            else:
                note(self, "ошибка замера, повтор через 5 мин")
            self.scan_after, self.last = now + MIN_SCAN_INTERVAL, -float("inf")
        else:
            note(self, "снимок готов")


def _monitor(history, path, stop, login):
    # Register first so the observer can be stopped while waiting for its target.
    # checked_directory below still validates every component before any scan.
    root = Path(os.path.abspath(path))
    if root.is_relative_to(history.directory):
        raise ValueError("Выбран служебный каталог.")

    def register():
        with history.connection() as db:
            at = time.time()
            db.execute("INSERT OR REPLACE INTO monitor VALUES(1,?,?,0)", (str(root), at))
            db.execute("INSERT OR REPLACE INTO watch_session VALUES(1,?,0,?,?)", (at, login, at))
            db.execute("DELETE FROM monitor_note")
            db.execute("UPDATE watch_drives SET note='' WHERE owner=?", (os.path.normcase(str(root)),))

    def heartbeat():
        with history.connection() as db:
            at = time.time()
            db.execute("UPDATE monitor SET beat=? WHERE id=1", (at,))
            db.execute("UPDATE watch_session SET beat=? WHERE id=1", (at,))

    def store(stage, operation, *args):
        return retry(stop, stage, operation, *args, recover_storage=True, reopen_once=True)

    def note(target, message):
        try:
            if target.root == root:
                store("note", history.note, message)
            else:
                store("note", history.drive_note, root, target.root, message)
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
        earliest = time.monotonic() + (LOGIN_DELAY if login else 0)
        primary = _Target(root, scan_after=earliest)
        targets = {root: primary}
        job = active = cancel = None
        memory_gate = resources.MemoryGate()
        paused = False
        next_heartbeat = 0
        try:
            if login:
                note(primary, "первый обход через 2 минуты после запуска")
            LOG.info("monitor started poll=%d drop=%d login=%d", POLL_SECONDS, DROP, login)
            interval = None
            while not stop.is_set():
                state = store("state", history.monitor_state)
                if state is None:
                    register_when_writable()
                    continue
                if state[2]:
                    break
                now = time.monotonic()
                desired = {root: None}
                for name, expected, _ in state[6]:
                    try:
                        drive = drive_root(name)
                    except ValueError:
                        continue
                    if drive.drive != root.drive and isinstance(expected, str) and expected.isdecimal():
                        desired[drive] = expected
                for path, target in list(targets.items()):
                    if path not in desired or desired[path] != target.expected:
                        target.disconnect()
                        if target is active:
                            cancel.removed = True
                        del targets[path]
                        LOG.info("drive removed drive=%s", path.drive)
                for path, expected in desired.items():
                    if path not in targets:
                        targets[path] = _Target(path, expected, scan_after=earliest)
                        LOG.info("drive added drive=%s", path.drive)
                if job and job.done():
                    if not cancel.removed:
                        active.complete(job, now, note, memory_gate)
                    job = active = cancel = None
                configured = state[5] if state[5] in INTERVALS else FULL_INTERVAL
                if interval != configured:
                    interval = configured
                    LOG.info("monitor interval=%d", interval)
                if bool(state[4]) != paused:
                    paused = bool(state[4])
                    LOG.info("monitor paused=%d", paused)
                    for target in targets.values():
                        target.disconnect()
                if not paused:
                    for target in targets.values():
                        target.poll(history, now, interval, target is active, store, note)
                    # Все диски опрашиваются независимо, но только один снимок занимает память.
                    waiting = [t for t in targets.values() if t.queued is not None]
                    blocked = memory_gate.blocked
                    if job is None and waiting and memory_gate.ready(now):
                        active = min(waiting, key=lambda t: t.queued)
                        LOG.info("scan scheduled drive=%s wait_s=%.1f", active.root.drive, now - active.queued)
                        active.pending = active.queued = None
                        active.changed = False
                        note(active, "сканирование")
                        cancel = _ScanStop(stop)
                        active.cache.limit = usn.CACHE_LIMIT // len(targets)
                        job = worker.submit(background_capture, history, active.root, cancel, active.expected,
                                            active.cache, state[7])
                    elif memory_gate.blocked and not blocked:
                        for target in waiting:
                            note(target, MEMORY_WAIT)
                if now >= next_heartbeat:
                    # Активный кэш принадлежит рабочему потоку до завершения задания.
                    memory = resources.memory_sample()
                    if memory and memory[0] <= resources.low_threshold(memory[1]):
                        for target in targets.values():
                            if target is not active:
                                target.cache.release_saved()
                    try:
                        store("heartbeat", heartbeat)
                    except (sqlite3.DatabaseError, OSError) as exc:
                        if not storage_full(exc):
                            raise
                        log_failure("heartbeat", exc)
                    next_heartbeat = time.monotonic() + 12
                next_poll = min(t.poll_at for t in targets.values())
                stop.wait(3 if paused else max(.05, min(3, next_poll - time.monotonic())))
        finally:
            stop.set()
            worker.shutdown(wait=True)
            for target in targets.values():
                target.disconnect()
            try:
                with history.connection() as db:
                    db.execute("DELETE FROM monitor WHERE id=1")
                    db.execute("DELETE FROM monitor_note WHERE id=1")
                    db.execute("DELETE FROM watch_session WHERE id=1")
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


def startup_commands(root, directory=None, *, existing=False):
    args = command(root, directory)
    if existing:
        args.append("--existing-history")
    # Recognise registrations written before the login delay was added.
    return subprocess.list2cmdline([*args, "--after-login"]), subprocess.list2cmdline(args)


def set_startup(root, enabled, directory=None, *, packaged_entry=None, existing=False):
    import winreg
    value, legacy = startup_commands(root, directory, existing=existing)
    old = startup_value()
    # Never replace another installation's entry or silently change its scope.
    allowed = (value, legacy, *startup_commands(root, directory)) if existing else (value, legacy)
    if old and old not in allowed and (enabled or old != packaged_entry):
        raise ValueError("Автозапуск уже настроен для другой папки или копии WasteWatcher.")
    if enabled and not old:
        if len(value) > 260:
            raise ValueError("Путь слишком длинный для автозагрузки Windows.")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, value)
    elif not enabled and old:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
