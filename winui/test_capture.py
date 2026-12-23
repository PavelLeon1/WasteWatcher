"""Short interactive ETW check. The temporary file belongs to this test only."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from watcher.platform_io import file_measure

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "winui/WasteWatcher.Diagnostics/bin/Release/net10.0-windows/win-x64/WasteWatcher.Diagnostics.exe"
MIB = 1024 * 1024


def main():
    scratch = ROOT / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        command = [str(EXE), "--drive", scratch.drive[0], "--seconds", "24", "--elevate"]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, encoding="utf-8-sig") as child:
            first = child.stdout.readline()
            if not first or json.loads(first).get("state") != "ready":
                print("ETW unavailable", child.wait(), json.loads(first).get("error") if first else "")
                return 2
            print("ETW ready", flush=True)
            block = b"W" * MIB
            path = Path(directory) / "WasteWatcher-Allocation-Test.bin"
            allocated = []

            def checkpoint(stream):
                os.fsync(stream.fileno())
                # NTFS может выделить больше логической длины при последовательной записи.
                allocated.append(file_measure(path, path.stat())[1])
                time.sleep(4)

            with path.open("xb", buffering=0) as stream:
                stream.write(block)
                checkpoint(stream)
                for _ in range(32):
                    stream.write(block)
                checkpoint(stream)
                stream.seek(0)
                for _ in range(33):
                    stream.write(block)
                checkpoint(stream)
                stream.truncate(4 * MIB)
                checkpoint(stream)
            path.unlink()
            print("NTFS allocated", allocated)
            report = json.loads(child.stdout.readline())
            if child.wait() != 0:
                print("ETW failed", report.get("error"), report.get("code"))
                return 3
        print({k: v for k, v in report.items() if k not in ("writers", "candidates")})
        print("Matched at peak", any(c["process"]["pid"] == os.getpid() for c in report["candidates"]))
        matching = [row for row in report["writers"] if row["pid"] == os.getpid()]
        if not matching:
            print("No matching process", len(report["writers"]), "writers")
            return 4
        row = matching[0]
        print("Test process", {k: v for k, v in row.items() if k not in ("image", "started")})
        growth = row["peakObservedGrowth"]
        if growth != max(allocated) or row["requestedBytes"] < 65 * MIB:
            return 5
        decrease = sum(max(0, a - b) for a, b in zip(allocated, allocated[1:]))
        if row["noLongerVisible"] != allocated[-1] or report["lost"] or row["observedDecrease"] != decrease:
            return 6
        print("OK")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
