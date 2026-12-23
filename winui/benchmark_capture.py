"""Сравнение одного и того же набора копирований до, во время и после ETW."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes as ct
from ctypes import wintypes as wt
from datetime import datetime
import json
import os
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from watcher.platform_io import checked_root, file_measure
from .test_capture import EXE, MIB, ROOT

kernel = ct.WinDLL("kernel32", use_last_error=True)
kernel.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel.OpenProcess.restype = wt.HANDLE


class ProcessEntry(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD),
        ("heap", ct.c_size_t), ("module", wt.DWORD), ("threads", wt.DWORD),
        ("parent", wt.DWORD), ("priority", wt.LONG), ("flags", wt.DWORD),
        ("name", wt.WCHAR * 260),
    ]


def workers(parent):
    snapshot = wt.HANDLE(kernel.CreateToolhelp32Snapshot(2, 0))
    if snapshot.value == wt.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        entry = ProcessEntry()
        entry.size = ct.sizeof(entry)
        ok = kernel.Process32FirstW(snapshot, ct.byref(entry))
        while ok:
            if entry.name.lower() == EXE.name.lower() and (entry.pid == parent or entry.parent == parent):
                yield entry.pid
            ok = kernel.Process32NextW(snapshot, ct.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)


def times():
    values = [ct.c_ulonglong() for _ in range(3)]
    if not kernel.GetSystemTimes(*(ct.byref(v) for v in values)):
        raise ct.WinError(ct.get_last_error())
    idle, system, user = (v.value for v in values)
    return idle, system + user


def resources(handles):
    ticks = 0
    rss = 0
    for handle in handles:
        counters = [ct.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ct.byref(v) for v in counters)):
            raise ct.WinError(ct.get_last_error())
        ticks += counters[2].value + counters[3].value
        memory = (ct.c_size_t * 10)()
        memory[0] = ct.sizeof(memory)
        if not kernel.K32GetProcessMemoryInfo(handle, memory, ct.sizeof(memory)):
            raise ct.WinError(ct.get_last_error())
        rss += memory[2]
    return ticks, round(rss / MIB, 2)


def emit(label, **fields):
    print(json.dumps(dict(time=datetime.now().isoformat(timespec="seconds"), stage=label, **fields)), flush=True)


def pause_until(end):
    time.sleep(max(0, end - time.perf_counter()))


def copy_files(src, outputs, threads):
    flush = src.stat().st_size >= MIB

    def one(dst):
        shutil.copyfile(src, dst)
        if flush:
            with dst.open("r+b") as output:
                os.fsync(output.fileno())

    if threads == 1:
        for dst in outputs:
            one(dst)
    else:
        with ThreadPoolExecutor(max_workers=threads) as pool:
            list(pool.map(one, outputs))


class Bench:
    def __init__(self, base):
        self.base = base
        self.handles = []
        self.rows = []
        self.mode = "warmup"
        self.source = {}
        # Все файлы принадлежат только этому тесту. Данные не сжимаемы и повторяемы.
        rng = random.Random(2451)
        for size in (256 * MIB, 48 * MIB, 32 * 1024):
            path = base / f"source-{size}.dat"
            with path.open("xb") as stream:
                for _ in range(max(1, size // MIB)):
                    stream.write(rng.randbytes(min(MIB, size)))
                stream.flush()
                os.fsync(stream.fileno())
            self.source[size] = path

    def phase(self, label, action, **data):
        if shutil.disk_usage(self.base).free < 5 * 1024 * MIB:
            raise RuntimeError("Not enough free space for test")
        start_cpu, _ = resources(self.handles)
        idle, total = times()
        start = time.perf_counter()
        result = action()
        duration = time.perf_counter() - start
        new_idle, new_total = times()
        end_cpu, rss = resources(self.handles)
        row = dict(mode=self.mode, kind=label, seconds=round(duration, 5),
                   system_cpu=round(100 * (1 - (new_idle - idle) / max(new_total - total, 1)), 3),
                   monitor_cpu=round(100 * (end_cpu - start_cpu) / max(new_total - total, 1), 4),
                   rss_mib=rss, **data)
        if "mib" in data:
            row["mib_s"] = round(data["mib"] / duration, 3)
        self.rows.append(row)
        emit("phase", **row)
        return result

    def ordinary(self, seconds):
        def work():
            finish = time.perf_counter() + seconds
            with (self.base / "ordinary.tmp").open("xb") as stream:
                while time.perf_counter() < finish:
                    stream.write(b"O" * (256 * 1024))
                    stream.flush()
                    # Лёгкая активность с паузами, без обхода пользовательского диска.
                    self.source[32768].stat()
                    time.sleep(min(2, max(0, finish - time.perf_counter())))
        self.phase("ordinary", work)
        (self.base / "ordinary.tmp").unlink()

    def copy(self, kind, count, size, threads, hold=0):
        src = self.source[size]
        outputs = [self.base / f"out-{index:04}.dat" for index in range(count)]

        self.phase(kind, lambda: copy_files(src, outputs, threads), mib=count * size / MIB)
        if any(dst.stat().st_size != size for dst in outputs):
            raise RuntimeError("Short copy")
        if hold:
            allocated = sum(file_measure(p, p.stat())[1] for p in outputs)
            emit("checkpoint", mode=self.mode, allocated=allocated, files=count)
            time.sleep(hold)
        for dst in outputs:
            dst.unlink()
        return allocated if hold else None

    def copies(self, rounds):
        cases = [("large", 1, 256 * MIB, 1), ("parallel", 4, 48 * MIB, 4), ("small", 384, 32768, 4)]
        for i in range(rounds):
            for case in (cases if i % 2 == 0 else reversed(cases)):
                self.copy(*case)
                time.sleep(0.35)

    def stress(self, seconds):
        def work():
            # Повторные запросы записи и обработка метаданных в ограниченном объёме.
            with ExitStack() as stack:
                files = [stack.enter_context((self.base / f"rewrite-{i}").open("xb", buffering=0))
                         for i in range(16)]
                block = b"R" * 4096
                for _ in range(seconds):
                    end = time.perf_counter() + 1
                    for i in range(4096):
                        f = files[i % len(files)]
                        f.seek(0)
                        f.write(block)
                    for f in files:
                        os.fsync(f.fileno())
                    pause_until(end)
        self.phase("rewrite", work)
        for i in range(16):
            (self.base / f"rewrite-{i}").unlink()

    def control(self, mode, short):
        self.mode = mode
        self.phase("ambient", lambda: time.sleep(8 if short else 30))
        self.ordinary(8 if short else 30)
        self.copies(4)
        self.stress(8 if short else 25)

    def traced(self, short):
        seconds = 150 if short else 930
        self.mode = "on"
        command = [str(EXE), "--drive", self.base.drive[0], "--seconds", str(seconds), "--elevate"]
        emit("uac", duration=seconds)
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, encoding="utf-8-sig") as proc:
            line = proc.stdout.readline()
            if not line or json.loads(line).get("state") != "ready":
                raise RuntimeError(f"ETW did not start, exit={proc.wait()}")
            start = time.perf_counter()
            with ExitStack() as stack:
                for pid in workers(proc.pid):
                    handle = wt.HANDLE(kernel.OpenProcess(0x1000, False, pid))
                    if not handle:
                        raise ct.WinError(ct.get_last_error())
                    self.handles.append(handle)
                    stack.callback(kernel.CloseHandle, handle)
                if not self.handles:
                    raise RuntimeError("No accessible monitor processes")
                emit("ready", handles=len(self.handles))
                self.phase("ambient", lambda: time.sleep(12 if short else 90))
                self.ordinary(12 if short else 105)
                self.copies(4)
                self.stress(12 if short else 50)
                if not short:
                    for _ in range(4):
                        self.ordinary(60)
                        self.stress(20)
                self.copies(4)
                if not short:
                    self.phase("ambient", lambda: time.sleep(90))
                self.ordinary(max(0, start + seconds - 52 - time.perf_counter()))
                expected = self.copy("spike", 12, 48 * MIB, 4, hold=8)
                if time.perf_counter() >= start + seconds or proc.poll() is not None:
                    raise RuntimeError("Workload exceeded trace duration")
                self.phase("recovery", lambda: pause_until(start + seconds - 5))
            self.handles.clear()
            result = json.loads(proc.stdout.readline())
            if proc.wait() or result.get("cancelled") or result.get("version") != 1:
                raise RuntimeError("ETW incomplete")
            # Не выводим чужие имена процессов, PID и полные пути.
            writer = next((w for w in result["writers"] if w["pid"] == os.getpid()), {})
            cause = next((c for c in result["candidates"] if c["process"]["pid"] == os.getpid()), {})
            counters = ("elapsedSeconds", "initialFree", "minimumFree", "lowSecond", "finalFree",
                        "biggestDrop", "from", "to", "recovered", "historyFrom", "pagingWrites",
                        "events", "writes", "invalid", "unmapped", "lost", "skipped", "missed",
                        "measured", "shared", "cpuPercent", "peakWorkingSet")
            emit("etw", matched_growth=cause.get("growth"), writer_peak=writer.get("peakObservedGrowth"),
                 exact_match=cause.get("growth") == expected, **{k: result[k] for k in counters})

    def summary(self):
        for kind in ("ambient", "ordinary", "rewrite", "large", "parallel", "small"):
            rows = [r for r in self.rows if r["kind"] == kind and r["mode"] != "warmup"]
            groups = {mode: [r for r in rows if r["mode"] == mode] for mode in ("before", "on", "after")}
            field = "mib_s" if "mib_s" in rows[0] else "system_cpu"
            medians = {mode: statistics.median(r[field] for r in values) for mode, values in groups.items()}
            base = statistics.median(r[field] for r in groups["before"] + groups["after"])
            seconds = sum(r["seconds"] for r in groups["on"])
            monitor = sum(r["seconds"] * r["monitor_cpu"] for r in groups["on"]) / seconds
            emit("summary", kind=kind, field=field, **medians, base=base,
                 monitor_cpu=round(monitor, 4), max_rss_mib=max(r["rss_mib"] for r in groups["on"]),
                 delta=round((medians["on"] / base - 1) * 100 if field == "mib_s" else medians["on"] - base, 3))


def burst(base):
    # Отдельный PID для каждого пика. Источник уже подготовлен родительским процессом.
    src = base / f"source-{48 * MIB}.dat"
    outputs = [base / f"burst-{i}.dat" for i in range(12)]

    copy_files(src, outputs, 4)
    print(os.getpid(), sum(file_measure(path, path.stat())[1] for path in outputs), flush=True)
    time.sleep(5)
    for path in outputs:
        path.unlink()
    time.sleep(2)


def bursts(base):
    command = [str(EXE), "--drive", base.drive[0], "--seconds", "90", "--elevate"]
    expected = {}
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, encoding="utf-8-sig") as proc:
        line = proc.stdout.readline()
        if not line or json.loads(line).get("state") != "ready":
            raise RuntimeError(f"ETW did not start, exit={proc.wait()}")
        start = time.perf_counter()
        emit("ready", seconds=90)
        for i in range(4):
            if time.perf_counter() - start > 70 or proc.poll() is not None:
                emit("timeout", completed=len(expected))
                break
            args = [sys.executable, "-E", "-s", "-c",
                    "from winui.benchmark_capture import burst, Path, sys; burst(Path(sys.argv[1]))",
                    str(base)]
            with subprocess.Popen(args, stdout=subprocess.PIPE, text=True, cwd=ROOT) as child:
                pid, count = map(int, child.stdout.readline().split())
                if pid in expected or count != 576 * MIB or child.wait():
                    raise RuntimeError("Invalid burst")
                if time.perf_counter() - start >= 90:
                    emit("timeout", completed=len(expected))
                    break
                expected[pid] = count
                emit("checkpoint", number=i + 1, allocated=count)
        result = json.loads(proc.stdout.readline())
        if proc.wait() or result.get("cancelled"):
            raise RuntimeError("ETW incomplete")
    writers = {w["pid"]: w for w in result["writers"]}
    for i, (pid, size) in enumerate(expected.items(), 1):
        row = writers.get(pid, {})
        emit("burst", number=i, expected=size, growth=row.get("peakObservedGrowth"),
             requested=row.get("requestedBytes"), disappeared=row.get("noLongerVisible"))
    exact = sum(writers.get(pid, {}).get("peakObservedGrowth") == n for pid, n in expected.items())
    matched = any(c["process"]["pid"] in expected and c["growth"] == 576 * MIB
                  for c in result["candidates"])
    emit("check", unknown_peak=writers.get(0, {}).get("peakObservedGrowth"),
         exact=exact, matched=matched,
         **{k: result[k] for k in ("elapsedSeconds", "biggestDrop", "recovered", "lost", "missed",
                                   "skipped", "shared", "invalid", "cpuPercent", "peakWorkingSet")})
    if exact != 4 or not matched or result["lost"]:
        raise RuntimeError("Incomplete burst attribution")


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--short", action="store_true", help="150 секунд вместо 930")
    mode.add_argument("--bursts", action="store_true", help="До четырёх пиков от разных процессов за 90 секунд")
    args = parser.parse_args()
    (ROOT / "tmp").mkdir(exist_ok=True)
    scratch = checked_root(ROOT / "tmp")
    if shutil.disk_usage(scratch).free < 6 * 1024 * MIB:
        raise RuntimeError("Not enough free space")
    with tempfile.TemporaryDirectory(dir=scratch, prefix="etw-bench-") as temp:
        bench = Bench(Path(temp))
        if args.bursts:
            bursts(bench.base)
            return
        bench.copies(1)
        bench.control("before", args.short)
        bench.traced(args.short)
        bench.control("after", args.short)
        bench.summary()


if __name__ == "__main__":
    main()
