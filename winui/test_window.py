r"""Run from the repository root with .venv\Scripts\python.exe -m winui.test_window."""
from datetime import datetime
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import time

from watcher.history import History, PROJECT
from watcher.observer_controls import configure, configure_drive, overview
from watcher.platform_io import monitor_running, signal_monitor
from watcher.scanning import MIB, Snapshot


def populate(directory):
    db = History(directory)
    at = datetime(2026, 12, 21, 13).timestamp()
    root = PROJECT.anchor

    volume = str(Path(root).stat().st_dev)

    def save(end, free, sizes, *, capacity=250 * 1024 * MIB):
        incremental = end > at
        stats = dict(elapsed_ms=28000 if incremental else 100000, cpu_ms=18000 if incremental else 60000,
                     measured=125 if incremental else 1000, reused=875 if incremental else 0,
                     reused_dirs=40 if incremental else 0, cache_bytes=15 * MIB,
                     speed="auto", background=1, power="mains")
        if incremental:
            stats["resources"] = dict(availableMiB=377, memoryLimited=4, minFrequency=8,
                                      maxFrequency=100, busyFrequency=17, lowBusyStreak=3)
        db.save(Snapshot(root, volume, end - 35, end, free=free * MIB, capacity=capacity,
                         folders={key: [size * MIB, size * MIB, 1] for key, size in sizes.items()},
                         free_min=(free - (3593 if end == at else 0)) * MIB, free_max=free * MIB), stats=stats)

    # Снижение до самого первого полного снимка. Карта для него недоступна.
    db.sample(root, volume, at - 86460, 76000 * MIB)
    save(at - 86400, 75000, {"Программы": 89000, "Windows": 60000, "Видеозаписи": 17000}, capacity=None)
    save(at, 74000, {"Программы": 90000, "Windows": 60000, "Видеозаписи": 17000})
    for i in range(1, 180):
        if i not in range(101, 107):
            free = 74000 - i * 4 - (1450 if 45 < i < 50 else 0) - (900 if i > 127 else 0)
            db.sample(root, volume, at + i * 60, free * MIB)
    # Как в рабочей истории, суммарный рост за пределами первой восьмёрки
    # больше прироста одной крупнейшей папки. Общий баланс не меняется.
    save(at + 10800, 72380, {"Программы": 90360, "Windows": 58400, "Видеозаписи": 17850,
                            **{f"Кэш {i}": 100 for i in range(15)},
                            "Проекты/Эскизы": 250, "Загрузки": 140, "Фото": 100, "Рабочий стол": 20})
    row = dict(drive=root[0].upper(), volume=volume, start=at + 45 * 60, low=at + 46 * 60 - 1,
               drop=1450 * MIB, recovered=1400 * MIB, lost=0, skipped=0, missed=2,
               candidates=[dict(name="DemoWriter", growth=1400 * MIB)])
    (directory / "disk-diagnostics.json").write_text(json.dumps(dict(version=1, items=[row])), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--theme", action="store_true", help="Проверить восстановление темы после перезапуска")
    parser.add_argument("--controls", action="store_true", help="Проверить управление на отдельной папке")
    parser.add_argument("--drives", action="store_true", help="Проверить переключение истории двух дисков")
    parser.add_argument("--preview-build", action="store_true", help="Использовать отдельную сборку bin/preview")
    parser.add_argument("--trace", action="store_true", help="Проверить живой сеанс ETW через UAC")
    args = parser.parse_args()
    (PROJECT / "tmp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=PROJECT / "tmp") as tmp:
        directory = Path(tmp) / "История данных"
        populate(directory)
        path = directory / "history.sqlite3"
        initial = path.read_bytes()
        command = ["pwsh", "-NoProfile", "-File", str(PROJECT / "winui" / "Test-Window.ps1"), str(directory)]
        if args.preview_build:
            command.append("-PreviewBuild")
        if args.theme:
            command.append("-Theme")
        if args.trace:
            from .benchmark_capture import Bench
            bench = Bench(Path(tmp))
            command.append("-Trace")
        with subprocess.Popen(command, cwd=PROJECT, stdout=subprocess.PIPE, text=True, encoding="utf-8") as child:
            for line in child.stdout:
                print(line.strip(), flush=True)
                if args.trace and line.strip() == "TRACE_BEGIN":
                    bench.copy("spike", 12, 48 * MIB, 4, hold=6)
            if child.wait():
                raise RuntimeError("UI automation failed")
        if args.trace:
            rows = json.loads((directory / "disk-diagnostics.json").read_bytes())["items"]
            if len(rows) != 2 or not any(c["name"].lower().startswith("python") and c["growth"] == 576 * MIB
                                         for c in rows[0]["candidates"]):
                raise RuntimeError("Missing or incomplete process attribution")
        if path.read_bytes() != initial:
            raise RuntimeError("The test database changed")
        if args.drives:
            from watcher.platform_io import drive_type
            other = next(Path(f"{letter}:/") for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                         if drive_type(f"{letter}:/") == 3 and letter != PROJECT.drive[0])
            configure_drive(directory, Path(PROJECT.anchor), str(other), True)
            end = datetime(2026, 12, 21, 16, 5).timestamp()
            History(directory, existing=True).save(Snapshot(
                str(other), str(other.stat().st_dev), end - 20, end, free=41 * 1024 * MIB,
                capacity=256 * 1024 * MIB, folders={".": [100 * MIB, 100 * MIB, 1]}))
            subprocess.run([*command, "-OtherDrive", other.drive[0]], check=True, timeout=100)
            info = overview(directory, True)
            if len(info["drives"]) != 1 or info["count"] != 4:
                raise RuntimeError("Detached drive or history mismatch")
        if args.controls:
            target = Path(tmp) / "Локальная папка"
            target.mkdir()
            source = target / "example.txt"
            source.write_bytes(b"test" * 2048)
            configure(directory, "area", str(target))
            try:
                subprocess.run([*command, "-Controls"], check=True, timeout=100)
                state = overview(directory, True)
                if (state["running"] or len(state["recent"]) < 2 or state["profile"] != "detailed"
                        or state["interval"] != 7200 or state["speed"] != "quiet"):
                    raise RuntimeError("Observer settings or snapshots missing")
                if source.read_bytes() != b"test" * 2048:
                    raise RuntimeError("The scanned file changed")
            finally:
                if monitor_running(directory):
                    signal_monitor(directory)
                    for _ in range(100):
                        if not monitor_running(directory):
                            break
                        time.sleep(.1)


if __name__ == "__main__":
    main()
