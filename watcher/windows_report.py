"""One interactive Windows allocation report. The observer never calls this module."""
import ctypes as ct
from ctypes import wintypes as wt
import logging
import os
from pathlib import Path
import re
import time
import uuid

from . import platform_io as io

LOG = logging.getLogger("wastewatcher")
MAX_DRIFT = 64 * 1024**2


class Declined(Exception):
    pass


class _ExecuteInfo(ct.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("fMask", wt.DWORD), ("hwnd", wt.HWND),
        ("lpVerb", wt.LPCWSTR), ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR),
        ("lpDirectory", wt.LPCWSTR), ("nShow", ct.c_int), ("hInstApp", wt.HINSTANCE),
        ("lpIDList", wt.LPVOID), ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY),
        ("dwHotKey", wt.DWORD), ("hIcon", wt.HANDLE), ("hProcess", wt.HANDLE)]


# The elevated child receives no filesystem path from the caller. It only
# sends data to a local, single-use, write-only pipe with anonymous impersonation.
_COMMAND = r"""
$ErrorActionPreference = 'Stop'
$PSModuleAutoLoadingPreference = 'None'
$drive = '@DRIVE@:'
$fs = [IO.Path]::Combine([Environment]::SystemDirectory,'fsutil.exe')
$info = & $fs fsinfo ntfsinfo $drive
if ($LASTEXITCODE -ne 0) { exit 2 }
$id = [regex]::Match(($info -join ' '),'0x[0-9a-fA-F]+').Value
$report = & $fs volume allocationreport $drive
if ($LASTEXITCODE -ne 0) { exit 3 }
$shadows = 'unknown'
try {
    $allocated = [uint64]0
    $used = [uint64]0
    $query = [wmisearcher]'SELECT * FROM Win32_ShadowStorage'
    foreach ($store in $query.Get()) {
        if (([wmi]$store.DiffVolume).DriveLetter -eq $drive) {
            $allocated += [uint64]$store.AllocatedSpace
            $used += [uint64]$store.UsedSpace
        }
    }
    $shadows = [string]$allocated + ' ' + [string]$used
} catch {}
$payload = @($id,$shadows) + $report
$bytes = [Text.Encoding]::UTF8.GetBytes(($payload -join [char]10))
if ($bytes.Length -gt 65536) { exit 4 }
$pipe = [IO.Pipes.NamedPipeClientStream]::new('.','@PIPE@',
    [IO.Pipes.PipeDirection]::Out,[IO.Pipes.PipeOptions]::None,
    [Security.Principal.TokenImpersonationLevel]::Anonymous)
try {
    $pipe.Connect(3000)
    $pipe.Write($bytes,0,$bytes.Length)
    $pipe.WaitForPipeDrain()
} finally { $pipe.Dispose() }
"""


def _launch(letter, name):
    if not re.fullmatch("[A-Z]", letter) or not re.fullmatch("WasteWatcher-[0-9a-f]{32}", name):
        raise ValueError("Invalid report parameters")
    system = ct.create_unicode_buffer(32768)
    length = io.api("GetSystemDirectoryW", wt.UINT, wt.LPWSTR, wt.UINT)(system, len(system))
    if not 0 < length < len(system):
        raise ct.WinError(ct.get_last_error())
    shell = Path(system.value) / "WindowsPowerShell/v1.0/powershell.exe"
    command = _COMMAND.replace("@DRIVE@", letter).replace("@PIPE@", name)
    # SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI.
    params = _ExecuteInfo(cbSize=ct.sizeof(_ExecuteInfo), fMask=0x540, lpVerb="runas",
                          lpDirectory=system.value, lpFile=str(shell), nShow=0,
                          lpParameters='-NoProfile -NonInteractive -Command "' + command + '"')
    execute = ct.WinDLL("shell32", use_last_error=True).ShellExecuteExW
    execute.argtypes = [ct.POINTER(_ExecuteInfo)]
    execute.restype = wt.BOOL
    if not execute(ct.byref(params)) or not params.hProcess:
        if ct.get_last_error() == 1223:
            raise Declined()
        raise ct.WinError(ct.get_last_error())
    return params.hProcess


def _receive(pipe, process, cancelled):
    peek = io.api("PeekNamedPipe", wt.BOOL, wt.HANDLE, wt.LPVOID, wt.DWORD,
                  wt.LPVOID, wt.LPVOID, wt.LPVOID)
    client_pid = io.api("GetNamedPipeClientProcessId", wt.BOOL, wt.HANDLE, wt.LPVOID)
    process_id = io.api("GetProcessId", wt.DWORD, wt.HANDLE)(process)
    read = io.api("ReadFile", wt.BOOL, wt.HANDLE, wt.LPVOID, wt.DWORD, wt.LPVOID, wt.LPVOID)
    deadline = time.monotonic() + 60
    available, pid, count = wt.DWORD(), wt.DWORD(), wt.DWORD()
    while time.monotonic() < deadline and not cancelled():
        if peek(pipe, None, 0, None, ct.byref(available), None) and available.value:
            if (not process_id or not client_pid(pipe, ct.byref(pid)) or pid.value != process_id
                    or available.value > 65536):
                raise ValueError("Invalid report sender or length")
            buf = ct.create_string_buffer(65536)
            if not read(pipe, buf, len(buf), ct.byref(count), None):
                raise ct.WinError(ct.get_last_error())
            return buf.raw[:count.value].decode("utf-8")
        if io.wait_one(process, 100) != 258:  # WAIT_TIMEOUT
            raise OSError("Report process exited without data")
    raise TimeoutError()


def request(root, cancelled):
    if os.name != "nt" or not re.fullmatch(r"[a-zA-Z]:\\", str(root)):
        raise ValueError("A local drive is required")
    name = "WasteWatcher-" + uuid.uuid4().hex
    create = io.api("CreateNamedPipeW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD,
                    wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPVOID)
    # Inbound, first instance only, message mode, reject remote clients.
    pipe = create("\\\\.\\pipe\\" + name, 0x80001, 0xE, 1, 0, 65536, 3000, None)
    if pipe == io.invalid:
        raise ct.WinError(ct.get_last_error())
    try:
        process = _launch(root.drive[0].upper(), name)
        try:
            return _receive(pipe, process, cancelled)
        finally:
            io.close(process)
    finally:
        io.close(pipe)


def _bytes(line):
    # fsutil groups thousands according to the Windows regional settings.
    field = line.rsplit(":", 1)[-1].lstrip()
    value = re.match(r"[0-9][0-9\s,.'\u00a0\u202f]*", field)
    if not value:
        raise ValueError("Missing byte count")
    return int(re.sub("[^0-9]", "", value[0]))


def parse_report(text, snap):
    """Use the non-verbose fsutil layout and verify its two independent balances."""
    serial, shadows, *lines = text.splitlines()
    if not re.fullmatch("0x[0-9a-fA-F]+", serial) or int(serial, 16) != int(snap.volume):
        raise ValueError("Volume mismatch")
    lines = [line for line in lines if line.strip()]
    # Total, free, reserved and allocated clusters, followed by cluster size.
    capacity, free, reserved, allocated = [_bytes(line.split("(", 1)[1]) for line in lines[:4]]
    # Free clusters and allocation totals can change while fsutil is running.
    drift = max(abs(free + allocated - capacity), abs(free - reserved - snap.free),
                abs(allocated + reserved - (capacity - snap.free)))
    if capacity != snap.capacity or reserved > free or drift > MAX_DRIFT:
        raise ValueError("Cluster balance mismatch")
    # The four top-level byte summaries are NTFS, System Volume Information,
    # user directories and user files. Reject other layouts, including /v.
    groups = [i for i, line in enumerate(lines) if i > 4 and not line[0].isspace()
              and "(" in line and ":" in line and not line.startswith("0x")]
    if len(groups) != 4 or not lines[groups[1]].startswith("System Volume Information"):
        raise ValueError("Unknown allocation layout")
    ntfs, system, directories, files = [_bytes(lines[i]) for i in groups]
    if ntfs + system + directories + files != allocated:
        raise ValueError("Allocation balance mismatch")
    # Each stream group contains count, allocated count, allocated bytes.
    default, named, metadata = [_bytes(lines[groups[3] + i]) for i in (3, 6, 9)]
    if default + named + metadata != files:
        raise ValueError("Stream balance mismatch")
    report = dict(ntfs=ntfs, system=system, directories=directories, streams=named + metadata,
                  drift=drift)
    if re.fullmatch(r"[0-9]+ [0-9]+", shadows):
        shadow, used = map(int, shadows.split())
        if 0 < used <= shadow <= system:
            report.update(shadow=shadow, shadow_used=used)
    return report


def categories(report):
    result = {"Системные файлы NTFS": report["ntfs"], "Структуры каталогов": report["directories"],
              "Дополнительные потоки и метаданные": report["streams"]}
    if "shadow" in report:
        result["Теневые копии · выделено"] = report["shadow"]
        result["Прочие данные System Volume Information"] = report["system"] - report["shadow"]
    else:
        result["System Volume Information"] = report["system"]
    return {k: v for k, v in result.items() if v}


def diagnose(snap, cancelled):
    """Attach the summary only after successful validation. Always keep normal results on failure."""
    started = time.monotonic()
    root = Path(snap.root)
    try:
        # A readable SVI could already have contributed files and hard links.
        svi = next((p for p in snap.holes if p.casefold() == "system volume information"), None)
        if (not root.anchor or root != Path(root.anchor) or not snap.capacity or snap.diagnostic
                or not svi or snap.holes[svi] != {"tree:нет доступа": 1}
                or any(snap.folders.get(svi, ()))
                or any(p.startswith(svi + "/") for p in snap.folders)):
            return "Для этого снимка нельзя безопасно отделить системные данные."
        if svi in snap.folders:
            index = list(snap.folders).index(svi)
            if any(index in row[2:] for row in snap.hard_links):
                return "Часть системных файлов уже учтена в папках."
        text = request(root, cancelled)
        report = parse_report(text, snap)
        report["at"] = time.time()
        _, info = io.checked_directory(root)
        amounts = categories(report)
        measured = sum(row[1] for row in snap.folders.values()) + sum(snap.extra_allocations.values())
        if (str(info.st_dev) != snap.volume or not 0 <= report["at"] - snap.finished <= 120
                or measured + sum(amounts.values()) > snap.capacity - snap.free
                or amounts.keys() & snap.extra_allocations.keys()):
            raise ValueError("Stale or overlapping report")
    except Declined:
        LOG.info("diagnostic declined")
        return "Запрос прав отменён."
    except (OSError, ValueError, IndexError, AttributeError) as exc:
        LOG.warning("diagnostic unavailable reason=%s code=%s elapsed_s=%.2f",
                    type(exc).__name__, getattr(exc, "winerror", None), time.monotonic() - started)
        return "Не удалось получить или проверить свежую сводку Windows."
    snap.diagnostic = report
    snap.extra_allocations.update(amounts)
    LOG.info("diagnostic complete elapsed_s=%.2f extra_bytes=%d drift_bytes=%d shadow_split=%s",
             time.monotonic() - started, sum(amounts.values()), report["drift"], "shadow" in report)
    return ""
