"""Управление наблюдателем WinUI. Опрос состояния не запускает миграции и обходы."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

from . import history, monitor, views
from .drops import DropWindow
from .platform_io import checked_root, monitor_running, signal_monitor


@contextmanager
def reader(directory):
    directory = checked_root(directory)
    history.prepare(directory, existing=True)
    path = directory / "history.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if db.execute("PRAGMA application_id").fetchone()[0] != history.APP_ID:
            raise ValueError("Foreign database")
        yield db


def registration(root, directory, isolated):
    if isolated or os.name != "nt":
        return "isolated", None
    try:
        old = monitor.startup_value()
    except OSError:
        return "unknown", None
    if not old:
        return "off", None
    if old in (*monitor.startup_commands(root, directory), *monitor.startup_commands(root, directory, existing=True)):
        return "on", None
    # Узнаём только точную команду своей установленной копии. Ничего из реестра не выполняем.
    exe = history.PROJECT / "dist" / "WasteWatcher.exe"
    if exe.is_file():
        for suffix in (["--after-login"], []):
            if old == subprocess.list2cmdline([str(exe), "--watch", str(root), *suffix]):
                return "installed", old
    return "other", None


def target_path(value, directory):
    if not isinstance(value, str) or not Path(value).is_absolute() or "\0" in value:
        raise ValueError("Invalid scope")
    root = checked_root(value)
    if root.is_relative_to(directory):
        raise ValueError("Internal directory")
    return root


def live_session(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_session'").fetchone():
        return db.execute("""SELECT paused,login,started FROM watch_session
                             JOIN monitor USING(id,beat) WHERE id=1""").fetchone()


def configure_drive(directory, primary, value, enabled):
    """Дополнительные диски не меняют команду запуска основной области."""
    root = monitor.drive_root(value)
    if root.drive == primary.drive or root.is_relative_to(directory):
        raise ValueError("Duplicate or internal drive")
    owner = os.path.normcase(str(primary))
    volume = None
    if enabled:
        from .platform_io import drive_type
        if drive_type(str(root)) not in (2, 3, 6):
            raise ValueError("Unsupported drive")
        volume = str(target_path(value, directory).stat().st_dev)
        if volume == str(checked_root(primary).stat().st_dev):
            raise ValueError("Same volume")
    store = history.History(directory, existing=True, timeout=3)
    with store.connection() as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        _, interval, profile, alerts = history.preferences(db)
        if enabled:
            if any(name == value or expected == volume for name, expected, _ in history.extra_drives(db, primary)):
                raise ValueError("Already watched")
            db.execute("INSERT OR REPLACE INTO watch_drives VALUES(?,?,?,1,'')", (owner, value, volume))
        elif not db.execute("UPDATE watch_drives SET enabled=0,note='' WHERE owner=? AND target=? AND enabled=1",
                            (owner, value)).rowcount:
            raise ValueError("Unknown drive")
        db.execute("INSERT OR REPLACE INTO watch_options VALUES(1,?,?,?,?)", (str(primary), interval, profile, alerts))


def scan_resources(db, number):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_resources'").fetchone():
        return None
    row = db.execute("""SELECT available_mib,memory_limited,min_frequency,max_frequency,
                               busy_frequency,low_busy_streak FROM scan_resources WHERE id=?""",
                     (number,)).fetchone()
    if not row:
        return None
    available, limited, low, high, busy, streak = row
    if any(type(n) is not int or not 0 <= n < 2**31 for n in (limited, streak)):
        return None
    if available is not None and (type(available) is not int or not 0 <= available < 2**31):
        return None
    if any(type(n) is not int or not 1 <= n <= 1000 for n in (low, high, busy) if n is not None):
        return None
    if (low is None) != (high is None) or (low is not None and low > high):
        return None
    if busy is not None and (low is None or not low <= busy <= high):
        return None
    if streak and (busy is None or busy > 50):
        return None
    return dict(availableMiB=available, memoryLimited=limited, minFrequency=low, maxFrequency=high,
                busyFrequency=busy, lowBusyStreak=streak)


def scan_stats(db, key, volume, number):
    """Читаем только счётчики последнего снимка. Старая история остаётся доступной."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_stats'").fetchone():
        return None
    row = db.execute("""SELECT elapsed_ms,cpu_ms,measured,reused,reused_dirs,cache_bytes,speed,background,power
                        FROM scan_stats WHERE id=?""", (number,)).fetchone()
    if not row or any(type(n) is not int or not 0 <= n < 2**53 for n in row[:6]):
        return None
    elapsed, cpu, measured, reused, directories, storage, speed, background, power = row
    result = dict(elapsedMs=elapsed, cpuMs=cpu, measured=measured, reused=reused,
                  reusedDirs=directories, cacheBytes=storage, baseline=None,
                  resources=scan_resources(db, number))
    if directories and power in ("mains", "battery", "limited"):
        # Ручные замеры и замеры других томов не служат базой для фонового обхода.
        prior = db.execute("""SELECT s.id,m.elapsed_ms,m.cpu_ms FROM snaps s
                              JOIN scan_stats m ON m.id=s.id
                              WHERE s.target=? AND s.volume=? AND s.id<? AND m.reused_dirs=0
                                AND m.speed=? AND m.background=? AND m.power=? AND m.cache_bytes>0
                              ORDER BY s.id DESC LIMIT 1""", (key, volume, number, speed, background, power)).fetchone()
        if prior and all(type(n) is int and 0 <= n < 2**53 for n in prior):
            result["baseline"] = dict(number=prior[0], elapsedMs=prior[1], cpuMs=prior[2])
    return result


def drive_status(db, directory, target, expected, note, now, alerts):
    root = Path(target)
    key = os.path.normcase(target)
    try:
        volume = str(target_path(target, directory).stat().st_dev)
    except (OSError, ValueError):
        volume = None
    available = volume is not None and (expected is None or expected == volume)
    volume = expected or volume
    recent = db.execute("""SELECT id,at FROM snaps WHERE target=? AND volume=?
                           ORDER BY at DESC,id DESC LIMIT 10""", (key, volume)).fetchall()
    recent = [dict(number=i, at=at) for i, at in recent]
    if recent:
        recent[0]["stats"] = scan_stats(db, key, volume, recent[0]["number"])
    sample = db.execute("""SELECT at,free FROM samples WHERE target=? AND volume=?
                           ORDER BY at DESC LIMIT 1""", (key, volume)).fetchone()
    drop = None
    if alerts and available:
        window = DropWindow()
        for at, free in db.execute("""SELECT at,free FROM samples WHERE target=? AND volume=?
                                     AND at BETWEEN ? AND ? ORDER BY at""", (key, volume, now - 305, now)):
            window.observe(at, free)
        if window.active:
            drop = window.active.loss
    return dict(target=str(root), available=available, note=note, loss=drop,
                free=sample[1] if sample else None, sampleAt=sample[0] if sample else None,
                recent=recent)


def overview(directory, isolated=False):
    now = time.time()
    running = monitor_running(directory)
    with reader(directory) as db:
        target, interval, profile, alerts = history.preferences(db)
        speed = history.scan_speed(db)
        state = db.execute("""SELECT target,beat,stop,COALESCE(note,'') FROM monitor
                              LEFT JOIN monitor_note USING(id) WHERE id=1""").fetchone()
        fresh = views.observer_fresh(state, now) and not state[2]
        running = running or bool(fresh)
        session = live_session(db) if running else None
        if running and state:
            target = state[0]
        if not target:
            last = db.execute("SELECT target FROM snaps ORDER BY at DESC,id DESC LIMIT 1").fetchone()
            target = last[0] if last else history.PROJECT.anchor
        if not isinstance(target, str) or not Path(target).is_absolute():
            raise ValueError("Invalid scope")
        root = Path(target)
        used, count = db.execute("SELECT COALESCE(SUM(length(body)),0),COUNT(*) FROM snaps").fetchone()
        pins = history.pinned_sizes(db)
        notify = alerts and fresh and not (session and session[0])
        main = drive_status(db, directory, target, None, state[3] if fresh else "", now, notify)
        drives = [main]
        for name, expected, note in history.extra_drives(db, root):
            if monitor.drive_root(name).drive != root.drive:
                drives.append(drive_status(db, directory, name, expected, note if fresh and session else "", now,
                                           notify and session))
    startup, _ = registration(root, directory, isolated)
    if running and session is None:
        profile, interval = "balanced", 3600
    budget, age = history.retention_limits(profile)
    return dict(**main, drives=drives, running=running, fresh=bool(fresh),
                beat=state[1] if running and state else None,
                legacy=running and session is None, paused=bool(session and session[0]),
                started=session[2] if session else None, login=bool(session and session[1]),
                startup=startup, interval=interval, profile=profile, alerts=alerts, speed=speed,
                used=used, count=count, budget=budget, days=age // 86400,
                pinnedCount=len(pins), pinnedBytes=sum(pins.values()), pinBudget=history.PIN_BUDGET,
                database=(directory / "history.sqlite3").stat().st_size)


def configure(directory, action, value):
    store = history.History(directory, existing=True, timeout=3)
    with store.connection() as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        session = live_session(db)
        if action == "speed" and value in history.SPEEDS:
            db.execute("INSERT OR REPLACE INTO watch_speed VALUES(1,?)", (value,))
            return
        if action in ("pause", "resume"):
            if not session:
                raise ValueError("Unsupported session")
            db.execute("UPDATE watch_session SET paused=? WHERE id=1", (action == "pause",))
            return
        target, interval, profile, alerts = history.preferences(db)
        if action == "area":
            if monitor_running(directory):
                raise history.Busy()
            target = str(target_path(value, directory))
        elif action == "interval" and type(value) is int and value in history.INTERVALS:
            interval = value
        elif action == "profile" and value in ("compact", "balanced", "detailed"):
            profile = value
        elif action == "alerts" and type(value) is bool:
            alerts = value
        else:
            raise ValueError("Invalid option")
        db.execute("INSERT OR REPLACE INTO watch_options VALUES(1,?,?,?,?)", (target, interval, profile, alerts))


def capture(directory, root, expected=None):
    # Закрытие канала отменяет только собственный ручной замер. Транзакция сохранения атомарна.
    stop = threading.Event()

    def cancel_on_disconnect():
        try:
            os.read(0, 1)
        finally:
            stop.set()

    threading.Thread(target=cancel_on_disconnect, daemon=True).start()
    store = history.History(directory, existing=True, timeout=3)
    with store.connection() as db:
        speed = history.scan_speed(db)
    store.capture(root, stop.is_set, pace=monitor.BackgroundPace(stop, speed), expected_volume=expected)


def request(directory, command, isolated=False):
    action = command["action"]
    current = overview(directory, isolated)
    if action == "status":
        return current
    if command.get("target") != current["target"]:
        raise ValueError("Scope changed")
    root = Path(current["target"])
    value = command.get("value")
    if action == "stop" and current["running"]:
        if not signal_monitor(directory):
            raise history.Busy()
    elif action == "start" and not current["running"]:
        process = monitor.start_background(target_path(str(root), directory), directory)
        for _ in range(40):
            if process.poll() is not None:
                raise history.Busy()
            if monitor_running(directory):
                result = overview(directory, isolated)
                if result["fresh"] and not result["legacy"]:
                    return result
            time.sleep(.1)
        else:
            raise history.Busy()
    elif action == "startup" and not isolated and type(value) is bool:
        status, installed = registration(root, directory, isolated)
        if status not in ("installed", "off", "on"):
            raise ValueError("Other registration")
        if value:
            target_path(str(root), directory)
        monitor.set_startup(root, value, directory, packaged_entry=installed, existing=True)
    elif action == "capture":
        expected = None
        if value is not None:
            with reader(directory) as db:
                volumes = {name: key for name, key, _ in history.extra_drives(db, root)}
            root = monitor.drive_root(value)
            if value not in volumes:
                raise ValueError("Unknown drive")
            expected = volumes[value]
        capture(directory, target_path(str(root), directory), expected)
    elif action in ("addDrive", "removeDrive"):
        if current["legacy"]:
            raise history.Busy()
        configure_drive(directory, root, value, action == "addDrive")
    elif action == "area":
        with reader(directory) as db:
            if history.extra_drives(db, root):
                raise history.Busy()
        # Отказ до остановки, если выбраны сеть, ссылка или каталог самого хранилища.
        selected = target_path(value, directory)
        if current["running"]:
            if not signal_monitor(directory):
                raise history.Busy()
            for _ in range(100):
                if not monitor_running(directory):
                    break
                time.sleep(.1)
            else:
                raise history.Busy()
        configure(directory, action, str(selected))
    elif action in ("interval", "profile", "alerts", "pause", "resume", "speed"):
        if current["legacy"] and action != "alerts":
            raise history.Busy()
        configure(directory, action, value)
    else:
        raise ValueError("Invalid command")
    return overview(directory, isolated)
