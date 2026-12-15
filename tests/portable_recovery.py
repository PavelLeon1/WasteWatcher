"""Reproduce the two monitor outages with the actual Windows EXE, offline."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from watcher.history import History, PROJECT, prepare


def main(source):
    scratch = PROJECT / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as name:
        base = Path(name)
        exe = Path(shutil.copyfile(source, base / "WasteWatcher.exe"))
        local, runtime, root = (base / p for p in ("profile", "runtime", "test drive"))
        for folder in (local, runtime, root):
            folder.mkdir()
        (root / "sample").write_bytes(b"x" * 8192)
        settings = local / "WasteWatcher.Settings"
        prepare(settings)
        directory = base / "private-history"
        location = settings / "location.json"
        location.write_text(json.dumps({"directory": str(directory)}), encoding="utf-8")
        db = History(directory)
        original = db.capture(root)
        offline = directory.rename(base / "offline")
        startup = settings / "startup.log"
        log = directory / "monitor.log"
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "_PYI"))}
        env.update(LOCALAPPDATA=str(local), TEMP=str(runtime), TMP=str(runtime))

        def start(*args):
            return subprocess.Popen([exe, *args], cwd=base, env=env)

        def sql(query):
            with closing(sqlite3.connect(db.path.as_uri() + "?mode=ro", uri=True)) as con:
                row = con.execute(query).fetchone()
                return row[0] if row else None

        def until(probe, seconds=15):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                assert observer.poll() is None, f"Observer exited with {observer.returncode}"
                if probe():
                    return
                time.sleep(.1)
            raise TimeoutError("Observer did not reach expected state")

        def stop():
            assert start("--stop").wait(15) == 0
            assert observer.wait(15) == 0

        args = ("--watch", root, "--after-login")
        observer = start(*args)
        try:
            until(lambda: startup.exists() and "retry stage=storage" in startup.read_text("utf-8"))
            assert not directory.exists()
            stop()
            assert not directory.exists()
            print("Stop during offline startup passed.", flush=True)
            observer = start(*args)
            until(lambda: startup.read_text("utf-8").count("attempt=1 ") >= 2)
            offline.rename(directory)
            until(lambda: sql("SELECT COUNT(*) FROM samples") == 2)
            assert "recovered stage=storage" in startup.read_text("utf-8")
            assert directory.name not in startup.read_text("utf-8")
            first = sql("SELECT MAX(at) FROM samples")
            assert sql("SELECT MIN(at) FROM snaps") == original.finished
            time.sleep(1)
            beat = sql("SELECT beat FROM monitor")
            with closing(sqlite3.connect(db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                time.sleep(23)
                assert observer.poll() is None
                assert "retry stage=heartbeat" in log.read_text("utf-8")
                writer.rollback()
            until(lambda: sql("SELECT beat FROM monitor") > beat)
            until(lambda: "recovered stage=heartbeat" in log.read_text("utf-8"))
            print("Resumed from missing storage and a 23 s writer lock, same process.", flush=True)
            until(lambda: sql("SELECT COUNT(*) FROM snaps") == 2, seconds=140)
            delay = sql("SELECT MAX(at) FROM snaps") - first
            assert delay >= 119 and sql("SELECT COUNT(*) FROM samples") >= 5
            stop()
            assert sql("SELECT COUNT(*) FROM monitor") == 0
            assert sql("PRAGMA integrity_check") == "ok"
            print(f"Login delay {delay:.1f} s, original and new snapshots intact.", flush=True)
            with closing(sqlite3.connect(db.path)) as writer:
                writer.execute("BEGIN EXCLUSIVE")
                observer = start(*args)
                until(lambda: "error=OperationalError" in startup.read_text("utf-8"))
                stop()
                writer.rollback()
            print("Stop during an exclusive SQLite lock passed.", flush=True)
        finally:
            if observer.poll() is None:
                stop()


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else PROJECT / "dist" / "WasteWatcher.exe")
