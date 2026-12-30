import contextlib
import json
import logging
import logging.handlers
import os
import sqlite3
import stat
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import resources, usn, usn_store
from .platform_io import checked_directory, checked_root, indirect, signal_monitor
from .recovery import StorageOffline, error_code, offline, retry, sqlite_reopen, storage_full, transient
from .retention import HOUR, LIFETIME, Record, prune_ids
from .scanning import MIB, BackgroundPace, Cancelled, Snapshot, require_memory, scan

PROJECT = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
DATA = PROJECT / ".wastewatcher"
SIGNATURE = "WasteWatcher local data v1\n"
APP_ID = 0x57535431
LOG = logging.getLogger("wastewatcher")
SNAPSHOT_BUDGET = 384 * MIB
# Общий для всех областей. Оставляем минимум половину даже экономного профиля.
PIN_BUDGET = 96 * MIB
INTERVALS = (1800, 3600, 7200, 14400)
SPEEDS = ("auto", "adaptive", "quiet")
DATABASE_LIMIT = 512 * MIB
CAPACITY_HEADROOM = 8 * MIB


def scan_speed(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_speed'").fetchone():
        row = db.execute("SELECT speed FROM watch_speed WHERE id=1").fetchone()
        if row and row[0] in SPEEDS:
            return row[0]
    return "auto"


def retention_limits(profile):
    # Сбалансированный режим совпадает с форматом прежних версий.
    return {"compact": (192 * MIB, 14 * 86400), "balanced": (SNAPSHOT_BUDGET, LIFETIME),
            "detailed": (448 * MIB, 60 * 86400)}[profile]


def pinned_sizes(db):
    """Старые базы читаем без миграции. SQLite получает длину BLOB из заголовка."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='snapshot_pins'").fetchone():
        return {}
    return dict(db.execute("""SELECT p.id,length(s.body) FROM snapshot_pins p
                              JOIN snaps s ON s.id=p.id"""))


def preferences(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_options'").fetchone():
        row = db.execute("SELECT target,interval,profile,alerts FROM watch_options WHERE id=1").fetchone()
        if row:
            target, interval, profile, alerts = row
            if interval not in INTERVALS or profile not in ("compact", "balanced", "detailed") or alerts not in (0, 1):
                raise ValueError("Invalid observer settings")
            return target, interval, profile, bool(alerts)
    return None, 3600, "balanced", True


def extra_drives(db, primary):
    """Состав наблюдения привязан к основной области. Базы старых версий читаются без миграции."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_drives'").fetchone():
        return []
    return db.execute("""SELECT target,volume,note FROM watch_drives
                         WHERE owner=? AND enabled=1 ORDER BY target LIMIT 25""",
                      (os.path.normcase(str(primary)),)).fetchall()


@dataclass(frozen=True)
class HistoryUsage:
    """Global compressed storage and actual coverage of the selected scope."""
    used_bytes: int
    budget_bytes: int
    snapshot_count: int
    area_count: int
    oldest: float | None
    newest: float | None


class _PagePressure(Exception):
    """Internal rollback signal for an INSERT at the SQLite page limit."""


class UnconfirmedWrite(sqlite3.DatabaseError):
    """SQLite may have committed the measurement. Never insert it again."""


class Busy(Exception):
    pass


def safe_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if indirect(info, path=path) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Небезопасный путь для данных приложения: {path}")


def prepare(directory, *, existing=False):
    created = False
    if not existing:
        checked_root(directory.parent)
        try:
            directory.mkdir()
            created = True
        except FileExistsError:
            pass
    checked_root(directory)
    marker = directory / "owner"
    safe_file(marker)
    if created:
        with marker.open("x", encoding="ascii") as stream:
            stream.write(SIGNATURE)
    elif not marker.exists() or marker.read_text(encoding="ascii") != SIGNATURE:
        raise ValueError(f"Каталог занят другими данными: {directory}")
    # Include SQLite sidecars and all rotation destinations.
    for item in directory.iterdir():
        safe_file(item)
    return created


def setup_log(directory, role, verbose=False):
    for old in LOG.handlers[:]:
        if isinstance(old, logging.handlers.RotatingFileHandler):
            LOG.removeHandler(old)
            old.close()
    handler = logging.handlers.RotatingFileHandler(
        directory / (role + ".log"), maxBytes=1024 * 1024, backupCount=2, encoding="utf-8",
        delay=True,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s"))
    level = logging.DEBUG if verbose else logging.INFO
    handler.setLevel(level)
    LOG.setLevel(level)
    LOG.addHandler(handler)


@contextlib.contextmanager
def exclusive(path):
    safe_file(path)
    with path.open("a+b") as file:
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Busy("Уже выполняется другой замер или фоновое наблюдение.") from exc
        yield  # Closing the file releases the operating system lock, including on crashes.


def read_volume_reference(directory, snap):
    """Optional local diagnostic, independent of snapshots and never propagated into them."""
    if snap.diagnostic:
        return None
    try:
        checked_root(directory)
        path = directory / f"volume-{int(snap.volume):x}.json"
        if not path.exists():
            path = directory / "volume-reference.json"
        safe_file(path)
        with path.open("rb") as stream:
            data = json.loads(stream.read(4097))
        fields = ("system", "ntfs", "directories", "streams")
        if isinstance(data, dict) and ("shadow" in data or "shadow_used" in data):
            fields += ("shadow", "shadow_used")
        if (isinstance(data, dict) and data.get("volume") == snap.volume
                and data.get("capacity") == snap.capacity and snap.capacity
                and type(data.get("at")) is int and 0 < data["at"] <= time.time()
                and all(type(data.get(k)) is int and 0 <= data[k] <= snap.capacity for k in fields)
                and data.get("shadow_used", 0) <= data.get("shadow", 0) <= data["system"]):
            return data
    except (OSError, ValueError, RecursionError):
        pass
    return None


class History:
    def __init__(self, directory=DATA, *, timeout=10, existing=False):
        self.timeout = timeout
        self._next_thinning = 0
        self._next_maintenance = 0
        self.directory = Path(directory)
        created = prepare(self.directory, existing=existing)
        info = self.directory.lstat()
        self.identity = (info.st_dev, info.st_ino)
        self.path = self.directory / "history.sqlite3"
        self._file_identity = None
        with self.connection(create=created) as db:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if app_id != APP_ID:
                if app_id or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise ValueError("Файл базы принадлежит другому приложению.")
                db.execute(f"PRAGMA application_id={APP_ID}")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS snaps(
                    id INTEGER PRIMARY KEY, target TEXT, volume TEXT, at REAL, body BLOB);
                CREATE INDEX IF NOT EXISTS snap_time ON snaps(target, volume, at);
                CREATE INDEX IF NOT EXISTS snap_expiry ON snaps(at);
                CREATE TABLE IF NOT EXISTS snapshot_pins(
                    id INTEGER PRIMARY KEY REFERENCES snaps(id) ON DELETE RESTRICT);
                -- Защита при работе уже запущенного наблюдателя предыдущей версии.
                CREATE TRIGGER IF NOT EXISTS preserve_pinned_snapshot BEFORE DELETE ON snaps
                    WHEN EXISTS(SELECT 1 FROM snapshot_pins WHERE id=OLD.id)
                    BEGIN SELECT RAISE(IGNORE); END;
                CREATE TABLE IF NOT EXISTS scan_stats(
                    id INTEGER PRIMARY KEY REFERENCES snaps(id) ON DELETE CASCADE,
                    elapsed_ms INTEGER, cpu_ms INTEGER, measured INTEGER, reused INTEGER,
                    reused_dirs INTEGER, cache_bytes INTEGER, speed TEXT, background INTEGER, power TEXT);
                CREATE TABLE IF NOT EXISTS scan_resources(
                    id INTEGER PRIMARY KEY REFERENCES snaps(id) ON DELETE CASCADE,
                    available_mib INTEGER, memory_limited INTEGER, min_frequency INTEGER,
                    max_frequency INTEGER, busy_frequency INTEGER, low_busy_streak INTEGER);
                CREATE TABLE IF NOT EXISTS samples(target TEXT, volume TEXT, at REAL, free INTEGER);
                CREATE INDEX IF NOT EXISTS sample_time ON samples(target, volume, at);
                CREATE INDEX IF NOT EXISTS sample_expiry ON samples(at);
                CREATE TABLE IF NOT EXISTS monitor(
                    id INTEGER PRIMARY KEY CHECK(id=1), target TEXT, beat REAL, stop INTEGER);
                CREATE TABLE IF NOT EXISTS monitor_note(id INTEGER PRIMARY KEY CHECK(id=1), note TEXT);
                CREATE TABLE IF NOT EXISTS watch_options(
                    id INTEGER PRIMARY KEY CHECK(id=1), target TEXT, interval INTEGER, profile TEXT, alerts INTEGER);
                CREATE TABLE IF NOT EXISTS watch_speed(id INTEGER PRIMARY KEY CHECK(id=1), speed TEXT);
                CREATE TABLE IF NOT EXISTS watch_session(
                    id INTEGER PRIMARY KEY CHECK(id=1), beat REAL, paused INTEGER, login INTEGER, started REAL);
                CREATE TABLE IF NOT EXISTS watch_drives(
                    owner TEXT NOT NULL, target TEXT NOT NULL, volume TEXT NOT NULL,
                    enabled INTEGER NOT NULL, note TEXT NOT NULL, PRIMARY KEY(owner,target)) WITHOUT ROWID;
            """)

        info = self.path.lstat()
        self._file_identity = (info.st_dev, info.st_ino)

    def _checked_storage(self, *, create=False):
        _, info = checked_directory(self.directory)
        if (info.st_dev, info.st_ino) != self.identity:
            raise StorageOffline("Исходный каталог истории недоступен.")
        for suffix in ("", "-journal", "-wal", "-shm"):
            safe_file(Path(str(self.path) + suffix))
        if not create:
            info = self.path.lstat()
            if self._file_identity is not None and (info.st_dev, info.st_ino) != self._file_identity:
                raise StorageOffline("Исходный файл истории недоступен.")

    @contextlib.contextmanager
    def connection(self, *, create=False):
        self._checked_storage(create=create)
        try:
            if create:
                db = sqlite3.connect(self.path, timeout=self.timeout)
            else:
                uri = self.path.absolute().as_uri() + "?mode=rw"
                db = sqlite3.connect(uri, uri=True, timeout=self.timeout)
        except sqlite3.DatabaseError:
            # Translate confirmed disappearance, not unrelated I/O or corruption.
            self._checked_storage(create=create)
            raise
        try:
            self._checked_storage(create=create)
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={DATABASE_LIMIT // page_size}")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        except sqlite3.DatabaseError:
            self._checked_storage(create=create)
            raise
        finally:
            db.close()

    def usage(self, root, volume):
        with self.connection() as db:
            total, count, area_count, oldest, newest = db.execute("""
                SELECT COALESCE(SUM(length(body)), 0), COUNT(*),
                       COUNT(*) FILTER (WHERE target=?1 AND volume=?2),
                       MIN(at) FILTER (WHERE target=?1 AND volume=?2),
                       MAX(at) FILTER (WHERE target=?1 AND volume=?2)
                FROM snaps""", (os.path.normcase(str(root)), volume)).fetchone()
            budget, _ = retention_limits(preferences(db)[2])
        return HistoryUsage(total, budget, count, area_count, oldest, newest)

    @staticmethod
    def _expire(db, now, lifetime):
        # Both DELETEs are indexed and acquire the write lock before planning.
        cutoff = (now - lifetime,)
        db.execute("DELETE FROM snaps WHERE at < ? AND id NOT IN (SELECT id FROM snapshot_pins)", cutoff)
        db.execute("DELETE FROM samples WHERE at < ?", cutoff)

    @staticmethod
    def _thin(db, now, incoming, budget):
        pins = pinned_sizes(db)
        rows = [Record(*row) for row in db.execute("SELECT id,target,volume,at,length(body) FROM snaps")
                if row[0] not in pins]
        if incoming is not None:
            rows.append(incoming)
        remove = prune_ids(rows, now, budget - sum(pins.values()), incoming.key if incoming else None)
        db.executemany("DELETE FROM snaps WHERE id=?", ((key,) for key in remove))

    @staticmethod
    def _available_pages(db, limit):
        used = db.execute("PRAGMA page_count").fetchone()[0]
        reusable = db.execute("PRAGMA freelist_count").fetchone()[0]
        return max(0, limit - used) + reusable

    @classmethod
    def _reserve(cls, db, now, limit, page_size, wanted, *, incoming=None, elective=False, keep_pairs=True):
        """Recover real SQLite pages in eviction order, never graph samples.

        A soft reserve must not cost daily anchors or the last comparison
        pair. Only a failed write near max_page_count warrants a harder trim.
        No changes are committed separately from the triggering measurement.
        """
        available = cls._available_pages(db, limit)
        if available >= wanted:
            return
        rows = [Record(*row) for row in db.execute("""SELECT id,target,volume,at,length(body) FROM snaps
                                                    WHERE id NOT IN (SELECT id FROM snapshot_pins)""")]
        if incoming is not None and not elective:
            rows.append(incoming)
        sizes = {row.key: row.size for row in rows}
        victims = prune_ids(rows, now, 0, incoming.key if incoming else None,
                            preserve_daily=elective, preserve_pairs=keep_pairs)
        for key in victims:
            if elective and sizes[key] > 2 * (wanted - available) * page_size:
                # Do not discard a large snapshot just for a small reserve.
                continue
            db.execute("DELETE FROM snaps WHERE id=?", (key,))
            available = cls._available_pages(db, limit)
            if available >= wanted:
                break

    def maintain(self):
        """Called by the desktop reader, including when observation is off."""
        clock = time.monotonic()
        if clock < self._next_maintenance:
            return
        try:
            self._poll(time.time())
        except sqlite3.OperationalError as exc:
            if not transient(exc, False):
                raise
            LOG.debug("history maintenance deferred: database busy")
        self._next_maintenance = clock + 60

    def sample(self, root, volume, at, free):
        self._poll(at, (os.path.normcase(str(root)), volume, at, free))

    def _poll(self, at, sample=None, body=None, stats=None):
        thin = body is not None or at >= self._next_thinning
        # SQLITE_FULL may undo the whole transaction. Re-plan under a fresh
        # lock. First try with comparison pairs protected; only relax that
        # constraint for a snapshot that cannot otherwise be saved.
        reclaim = 0
        for attempt in range(3):
            committing = False
            try:
                with self.connection() as db:
                    if sample is None:
                        db.execute("PRAGMA busy_timeout=0")  # Defer cleanup behind another writer.
                    db.execute("BEGIN IMMEDIATE")
                    incoming = None
                    if body is not None:
                        key = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM snaps").fetchone()[0]
                        incoming = Record(key, sample[0], sample[1], at, len(body))
                    budget, lifetime = retention_limits(preferences(db)[2])
                    self._expire(db, at, lifetime)
                    if thin:
                        self._thin(db, at, incoming, budget)
                    if sample is not None:
                        self._insert(db, sample, incoming, body, attempt, reclaim, stats)
                        committing = True
                break
            except (sqlite3.DatabaseError, OSError, StorageOffline) as exc:
                # Exiting connection() commits and closes. An I/O failure
                # here cannot distinguish a rollback from a lost response.
                if committing and (sqlite_reopen(exc) or offline(exc)):
                    LOG.error("unconfirmed write stage=commit code=%s", error_code(exc))
                    raise UnconfirmedWrite("Не удалось подтвердить запись замера.") from exc
                raise
            except _PagePressure as exc:
                reclaim = exc.args[0]
                LOG.warning("history page quota tight; retrying with reduced detail attempt=%d", attempt+1)
        if thin:
            self._next_thinning = at + HOUR

    def _insert(self, db, sample, incoming, body, attempt, reclaim, stats=None):
        target, volume, at, _ = sample
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        limit = db.execute("PRAGMA max_page_count").fetchone()[0]
        # Scope text occurs in each row and its time index. Reserve extra
        # margin for B-tree splits ONLY when classifying a likely quota hit.
        payload = page_size - 4  # overflow pages include a next-page pointer
        scope = len(target.encode()) + len(volume.encode())
        sizes = [scope, scope]
        if incoming is not None:
            sizes.extend([scope, scope + len(body)])
            if stats:
                sizes.append(128)
                if stats.get("resources"):
                    sizes.append(128)
        overflow = sum(size // payload for size in sizes)
        bound = overflow + 4 * len(sizes)
        if reclaim:
            self._reserve(db, at, limit, page_size, reclaim, incoming=incoming,
                          keep_pairs=attempt == 1 or incoming is None)
        free = self._available_pages(db, limit)
        try:
            db.execute("INSERT INTO samples VALUES(?,?,?,?)", sample)
            if incoming is not None:
                db.execute("INSERT INTO snaps(id,target,volume,at,body) VALUES(?,?,?,?,?)",
                           (incoming.key, target, volume, at, body))
                if stats:
                    db.execute("""INSERT OR REPLACE INTO scan_stats VALUES(
                        :id,:elapsed_ms,:cpu_ms,:measured,:reused,:reused_dirs,:cache_bytes,:speed,:background,:power)""",
                               dict(stats, id=incoming.key))
                    if stats.get("resources"):
                        db.execute("""INSERT INTO scan_resources VALUES(
                            :id,:availableMiB,:memoryLimited,:minFrequency,:maxFrequency,
                            :busyFrequency,:lowBusyStreak)""", dict(stats["resources"], id=incoming.key))
        except sqlite3.DatabaseError as exc:
            # Do not retry arbitrary disk, integrity or COMMIT errors.
            if attempt >= 2 or free > bound or not storage_full(exc):
                raise
            raise _PagePressure(max(free + 1, overflow)) from exc

        reserve = min(CAPACITY_HEADROOM // page_size, limit // 64)
        if free < bound + reserve:
            self._reserve(db, at, limit, page_size, reserve, incoming=incoming, elective=True)

    def timeline(self, root, volume, start, end):
        with self.connection() as db:
            return db.execute("SELECT at,free FROM samples WHERE target=? AND volume=? AND at BETWEEN ? AND ? ORDER BY at",
                              (os.path.normcase(str(root)), volume, start, end)).fetchall()

    def timeline_edges(self, root, volume, start, end):
        args = (os.path.normcase(str(root)), volume, start, end)
        query = "SELECT at FROM samples WHERE target=? AND volume=? AND at BETWEEN ? AND ? ORDER BY at "
        with self.connection() as db:
            return tuple(db.execute(query + order + " LIMIT 1", args).fetchone() for order in ("ASC", "DESC"))

    def save(self, snap, *, stop=None, stats=None):
        target = os.path.normcase(snap.root)
        started = time.perf_counter()
        body = zlib.compress(json.dumps(snap.data(), ensure_ascii=True, separators=(",", ":")).encode(), 3)
        packed = time.perf_counter()
        if stop is None:
            self._store(snap, target, body, stats)
        else:
            retry(stop, "snapshot", self._store, snap, target, body, stats,
                  recover_storage=True, reopen_once=True)
        LOG.info("snapshot saved bytes=%d pack_s=%.3f store_s=%.3f",
                 len(body), packed - started, time.perf_counter() - packed)

    def _store(self, snap, target, body, stats=None):
        now = snap.finished
        if len(body) > SNAPSHOT_BUDGET:
            raise ValueError(f"Снимок превышает локальный лимит истории {SNAPSHOT_BUDGET // MIB} МиБ.")
        self._poll(now, (target, snap.volume, now, snap.free), body, stats)

    def index(self, root, volume, start=0, end=float("inf"), *, last_two=False):
        order = "at DESC,id DESC LIMIT 2" if last_two else "at,id"
        with self.connection() as db:
            rows = db.execute("SELECT id,at FROM snaps WHERE target=? AND volume=? AND at BETWEEN ? AND ? ORDER BY " + order,
                              (os.path.normcase(str(root)), volume, start, end)).fetchall()
        return rows[::-1] if last_two else rows

    def load(self, key):
        with self.connection() as db:
            row = db.execute("SELECT body FROM snaps WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("Снимок больше не хранится")
        return Snapshot(**json.loads(zlib.decompress(row[0])))

    def capture(self, root, cancelled=lambda: False, progress=lambda files, folders: None, *,
                pace=None, stop=None, diagnostic=None, expected_volume=None, cache=None):
        require_memory("start")
        observe = pace.observe() if isinstance(pace, BackgroundPace) else contextlib.nullcontext()
        with exclusive(self.directory / "scan.lock"), observe:
            if expected_volume and str(checked_root(root).stat().st_dev) != expected_volume:
                raise Cancelled()
            LOG.info("scan started")
            started, cpu = time.perf_counter(), time.thread_time()
            stats = {"measured": 0}
            run = None
            persistent = False
            if cache is not None:
                # Декодирование кэша и чтение USN тоже могут занять несколько секунд.
                next_check = time.monotonic() + 0.5

                def check_preparation():
                    nonlocal next_check
                    if cancelled():
                        return True
                    now = time.monotonic()
                    if now >= next_check:
                        require_memory("cache")
                        next_check = now + 0.5
                    return False

                root, info = checked_directory(root)
                persistent = (stop is not None and os.name == "nt" and root == Path(root.anchor)
                              and usn.io.drive_type(str(root)) == 3)
                if persistent and cache.restore_pending and cache.last is None:
                    require_memory("restore")
                    cache.last = usn_store.restore(self, root, info, cache.limit, check_preparation)
                    cache.checkpointed = cache.last is not None
                    cache.restore_pending = False
                require_memory("journal")
                run = cache.begin(root, info, check_preparation)
                require_memory("walk")
            try:
                result = scan(root, self.directory, cancelled, progress, pace, journal=run, counters=stats)
                if run and not run.finish(root):
                    if run.reused:
                        result = scan(root, self.directory, cancelled, progress, pace, counters=stats)
                    run = None
            except usn.InvalidJournal as exc:
                usn.failure(exc)
                run = None
                result = scan(root, self.directory, cancelled, progress, pace, counters=stats)
            # Время обхода включает USN и возможный повтор, без диагностики и записи БД.
            stats.update(elapsed_ms=round((time.perf_counter() - started) * 1000),
                         cpu_ms=round((time.thread_time() - cpu) * 1000),
                         reused=run.reused_files if run else 0, reused_dirs=run.reused if run else 0,
                         cache_bytes=run.rows.storage_bytes() if run else 0,
                         speed=getattr(pace, "speed", "manual"), background=int(stop is not None),
                         power=getattr(pace, "power", "unknown"))
            if isinstance(pace, BackgroundPace):
                stats["resources"] = pace.resources.summary()
            if expected_volume and result.volume != expected_volume:
                raise Cancelled()
            if diagnostic and not cancelled():
                diagnostic(result, cancelled)
            if cancelled():
                raise Cancelled()
            require_memory("pack")
            self.save(result, stop=stop, stats=stats)
            if cache is not None:
                cache.last = run
                cache.checkpointed = False
                if persistent and run is not None and not cancelled():
                    if resources.critical(resources.memory_sample()):
                        # Снимок уже сохранён. Не создаём дополнительные буферы DPAPI.
                        LOG.info("usn checkpoint save skipped reason=critical_memory")
                        cache.last = None
                    else:
                        cache.checkpointed = usn_store.save(self, root, run, result.finished, cancelled) is True
            if result.diagnostic:
                self._remember_report(result)
            return result

    def _remember_report(self, snap):
        """Publish the dated summary only after the snapshot commit. No elevated writes."""
        pending = None
        try:
            self._checked_storage()
            path = self.directory / f"volume-{int(snap.volume):x}.json"
            safe_file(path)
            data = dict(snap.diagnostic, volume=snap.volume, capacity=snap.capacity,
                        at=int(snap.diagnostic["at"]))
            with tempfile.NamedTemporaryFile(dir=self.directory, mode="w", encoding="utf-8",
                                             delete=False) as stream:
                pending = Path(stream.name)
                json.dump(data, stream)
            os.replace(pending, path)
        except (ValueError, OSError) as exc:
            LOG.warning("diagnostic reference unavailable code=%s", error_code(exc))
            if pending:
                with contextlib.suppress(OSError):
                    pending.unlink(missing_ok=True)

    def volume_reference(self, snap):
        if snap.diagnostic:
            return None
        try:
            self._checked_storage()
        except (OSError, ValueError):
            return None
        return read_volume_reference(self.directory, snap)

    def monitor_state(self):
        with self.connection() as db:
            state = db.execute("""SELECT monitor.target,monitor.beat,stop,COALESCE(note,''),
                                 COALESCE(paused,0),watch_options.interval
                                 FROM monitor LEFT JOIN monitor_note USING(id)
                                 LEFT JOIN watch_session USING(id,beat)
                                 LEFT JOIN watch_options USING(id) WHERE id=1""").fetchone()
            return (*state, extra_drives(db, state[0]), scan_speed(db)) if state else None

    def drive_note(self, primary, root, text):
        with self.connection() as db:
            db.execute("UPDATE watch_drives SET note=? WHERE owner=? AND target=? AND enabled=1",
                       (text, os.path.normcase(str(primary)), str(root)))

    def note(self, text):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO monitor_note VALUES(1,?)", (text,))

    def stop_monitor(self):
        if signal_monitor(self.directory):
            return
        with self.connection() as db:
            db.execute("UPDATE monitor SET stop=1 WHERE id=1")
