import contextlib
import json
import logging
import logging.handlers
import os
import sqlite3
import stat
import sys
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from .platform_io import checked_directory, checked_root, indirect, signal_monitor
from .recovery import retry, transient
from .retention import HOUR, LIFETIME, Record, prune_ids
from .scanning import MIB, Cancelled, Snapshot, scan

PROJECT = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
DATA = PROJECT / ".wastewatcher"
SIGNATURE = "WasteWatcher local data v1\n"
APP_ID = 0x57535431
LOG = logging.getLogger("wastewatcher")
SNAPSHOT_BUDGET = 384 * MIB
DATABASE_LIMIT = 512 * MIB


@dataclass(frozen=True)
class HistoryUsage:
    """Global compressed storage and actual coverage of the selected scope."""
    used_bytes: int
    budget_bytes: int
    snapshot_count: int
    area_count: int
    oldest: float | None
    newest: float | None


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


class History:
    def __init__(self, directory=DATA, *, timeout=10, existing=False):
        self.timeout = timeout
        self._next_thinning = 0
        self._next_maintenance = 0
        self.directory = Path(directory)
        prepare(self.directory, existing=existing)
        info = self.directory.lstat()
        self.identity = (info.st_dev, info.st_ino)
        self.path = self.directory / "history.sqlite3"
        with self.connection() as db:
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
                CREATE TABLE IF NOT EXISTS samples(target TEXT, volume TEXT, at REAL, free INTEGER);
                CREATE INDEX IF NOT EXISTS sample_time ON samples(target, volume, at);
                CREATE INDEX IF NOT EXISTS sample_expiry ON samples(at);
                CREATE TABLE IF NOT EXISTS monitor(
                    id INTEGER PRIMARY KEY CHECK(id=1), target TEXT, beat REAL, stop INTEGER);
                CREATE TABLE IF NOT EXISTS monitor_note(id INTEGER PRIMARY KEY CHECK(id=1), note TEXT);
            """)

    @contextlib.contextmanager
    def connection(self):
        _, info = checked_directory(self.directory)
        if (info.st_dev, info.st_ino) != self.identity:
            raise ValueError("Каталог данных изменился. Требуется повторный запуск.")
        for suffix in ("", "-journal", "-wal", "-shm"):
            safe_file(Path(str(self.path) + suffix))
        db = sqlite3.connect(self.path, timeout=self.timeout)
        try:
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={DATABASE_LIMIT // page_size}")
            with db:
                yield db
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
        return HistoryUsage(total, SNAPSHOT_BUDGET, count, area_count, oldest, newest)

    @staticmethod
    def _expire(db, now):
        # Both DELETEs are indexed and acquire the write lock before planning.
        cutoff = (now - LIFETIME,)
        db.execute("DELETE FROM snaps WHERE at < ?", cutoff)
        db.execute("DELETE FROM samples WHERE at < ?", cutoff)

    @staticmethod
    def _thin(db, now, incoming=None):
        rows = [Record(*row) for row in db.execute("SELECT id,target,volume,at,length(body) FROM snaps")]
        if incoming is not None:
            rows.append(incoming)
        remove = prune_ids(rows, now, SNAPSHOT_BUDGET, incoming.key if incoming else None)
        db.executemany("DELETE FROM snaps WHERE id=?", ((key,) for key in remove))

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

    def _poll(self, at, sample=None):
        thin = at >= self._next_thinning
        with self.connection() as db:
            if sample is None:
                db.execute("PRAGMA busy_timeout=0")  # Never queue idle cleanup behind another writer.
            self._expire(db, at)
            # If scans stall, thin hourly. Normal minute polls need no full pass.
            if thin:
                self._thin(db, at)
            if sample is not None:
                db.execute("INSERT INTO samples VALUES(?,?,?,?)", sample)
        if thin:
            self._next_thinning = at + HOUR

    def timeline(self, root, volume, start, end):
        with self.connection() as db:
            return db.execute("SELECT at,free FROM samples WHERE target=? AND volume=? AND at BETWEEN ? AND ? ORDER BY at",
                              (os.path.normcase(str(root)), volume, start, end)).fetchall()

    def timeline_edges(self, root, volume, start, end):
        args = (os.path.normcase(str(root)), volume, start, end)
        query = "SELECT at FROM samples WHERE target=? AND volume=? AND at BETWEEN ? AND ? ORDER BY at "
        with self.connection() as db:
            return tuple(db.execute(query + order + " LIMIT 1", args).fetchone() for order in ("ASC", "DESC"))

    def save(self, snap, *, stop=None):
        target = os.path.normcase(snap.root)
        body = zlib.compress(json.dumps(snap.data(), ensure_ascii=True, separators=(",", ":")).encode(), 3)
        if stop is None:
            self._store(snap, target, body)
        else:
            retry(stop, "snapshot", self._store, snap, target, body)
        LOG.info("snapshot saved bytes=%d", len(body))

    def _store(self, snap, target, body):
        now = snap.finished
        if len(body) > SNAPSHOT_BUDGET:
            raise ValueError(f"Снимок превышает локальный лимит истории {SNAPSHOT_BUDGET // MIB} МиБ.")
        with self.connection() as db:
            self._expire(db, now)
            # Reuse freed pages before inserting a possibly large BLOB. All
            # deletions roll back if either the snapshot or its sample fails.
            key = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM snaps").fetchone()[0]
            self._thin(db, now, Record(key, target, snap.volume, now, len(body)))
            db.execute("INSERT INTO snaps(id,target,volume,at,body) VALUES(?,?,?,?,?)",
                       (key, target, snap.volume, now, body))
            db.execute("INSERT INTO samples VALUES(?,?,?,?)", (target, snap.volume, now, snap.free))
        self._next_thinning = now + HOUR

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

    def capture(self, root, cancelled=lambda: False, progress=lambda files, folders: None, *, pace=None, stop=None):
        with exclusive(self.directory / "scan.lock"):
            LOG.info("scan started")
            result = scan(root, self.directory, cancelled, progress, pace)
            if cancelled():
                raise Cancelled()
            self.save(result, stop=stop)
            return result

    def monitor_state(self):
        with self.connection() as db:
            return db.execute("""SELECT target,beat,stop,COALESCE(note,'')
                                 FROM monitor LEFT JOIN monitor_note USING(id) WHERE id=1""").fetchone()

    def note(self, text):
        with self.connection() as db:
            db.execute("INSERT OR REPLACE INTO monitor_note VALUES(1,?)", (text,))

    def stop_monitor(self):
        if signal_monitor(self.directory):
            return
        with self.connection() as db:
            db.execute("UPDATE monitor SET stop=1 WHERE id=1")
