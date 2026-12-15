"""Retry only operations that can safely be restarted after rollback."""
import errno
import logging
import sqlite3
import time

from .scanning import Cancelled

LOG = logging.getLogger("wastewatcher")


class StorageOffline(ValueError):
    """The remembered directory is missing. Never create a replacement."""


def error_code(exc):
    if isinstance(exc, StorageOffline) and exc.__cause__:
        exc = exc.__cause__
    return (getattr(exc, "sqlite_errorcode", None) or getattr(exc, "winerror", None)
            or getattr(exc, "errno", None) or "-")


def log_failure(stage, exc):
    """Keep exception text, chained exceptions and traceback paths out of INFO logs."""
    LOG.error("failure stage=%s error=%s code=%s", stage, type(exc).__name__, error_code(exc))
    LOG.debug("details stage=%s", stage, exc_info=exc)


def transient(exc, startup):
    if isinstance(exc, sqlite3.OperationalError):
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            # Extended result codes carry the primary result in the low byte.
            return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        # Python 3.10 has no sqlite_errorcode.
        return str(exc).lower().startswith(("database is locked", "database is busy",
                                            "database table is locked", "database schema is locked"))
    if not startup:
        return False
    return (isinstance(exc, StorageOffline) or
            isinstance(exc, OSError) and (
                isinstance(exc, FileNotFoundError) or exc.errno in (errno.ENODEV, errno.EBUSY)
                or getattr(exc, "winerror", None) in (15, 21, 32, 33, 1167)))


def retry(stop, stage, operation, *args, startup=False):
    """Call a complete operation with fresh handles on each attempt."""
    started = time.monotonic()
    attempts, delay, next_log = 0, 1, 0
    while not stop.is_set():
        try:
            result = operation(*args)
        except (sqlite3.OperationalError, StorageOffline, OSError) as exc:
            if not transient(exc, startup):
                raise
            attempts += 1
            now = time.monotonic()
            if attempts <= 3 or now >= next_log:
                LOG.warning("retry stage=%s error=%s code=%s attempt=%d wait_s=%d",
                            stage, type(exc).__name__, error_code(exc), attempts, delay)
                next_log = now + 300
            if stop.wait(delay):
                break
            delay = min(delay * 2, 60 if startup else 3)
        else:
            if attempts:
                LOG.info("recovered stage=%s retries=%d elapsed_s=%.2f", stage, attempts,
                         time.monotonic() - started)
            return result
    raise Cancelled()
