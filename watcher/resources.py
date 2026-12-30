"""Сводные показатели Windows за один обход. Никаких данных об отдельных процессах."""
import ctypes as ct
import logging
import os
from contextlib import contextmanager
from functools import cache

from . import platform_io as io

LOG = logging.getLogger("wastewatcher")
MIB = 1024 ** 2
CRITICAL = 256 * MIB
RESUME = 512 * MIB

if os.name == "nt":
    from ctypes import wintypes as wt

    class MemoryStatus(ct.Structure):
        _fields_ = [("length", wt.DWORD), ("load", wt.DWORD),
                    ("total", ct.c_ulonglong), ("available", ct.c_ulonglong),
                    ("other", ct.c_ulonglong * 5)]

    _memory = io.api("GlobalMemoryStatusEx", wt.BOOL, ct.POINTER(MemoryStatus))

    class CounterValue(ct.Structure):
        # PDH_FMT_COUNTERVALUE содержит выровненный union. Читаем PDH_FMT_DOUBLE.
        _fields_ = [("status", wt.DWORD), ("value", ct.c_double)]


def memory_sample():
    if os.name == "nt":
        info = MemoryStatus()
        info.length = ct.sizeof(info)
        if _memory(ct.byref(info)) and 0 <= info.available <= info.total and info.total:
            return info.available, info.total
    return None


def low_threshold(total):
    return min(1024 * MIB, max(512 * MIB, total // 10))


def critical(memory):
    return memory is not None and memory[0] <= CRITICAL


class MemoryGate:
    """Общая очередь дисков. Пока мало памяти, продолжаются опросы свободного места."""
    def __init__(self):
        self.blocked = False
        self.good = 0
        self.next_check = 0

    def defer(self, now):
        if not self.blocked:
            LOG.info("scan deferred reason=critical_memory")
        self.blocked = True
        self.good = 0
        self.next_check = now + 3

    def ready(self, now):
        if self.blocked and now < self.next_check:
            return False
        memory = memory_sample()
        if critical(memory):
            self.defer(now)
        elif self.blocked:
            self.next_check = now + 3
            self.good = self.good + 1 if memory and memory[0] >= RESUME else 0
            if self.good >= 3:
                self.blocked = False
                LOG.info("scan resumed reason=memory_recovered")
        return not self.blocked


@cache
def _pdh():
    dll = ct.WinDLL("pdh.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    handle = wt.HANDLE
    dll.PdhOpenQueryW.argtypes = wt.LPCWSTR, ct.c_size_t, ct.POINTER(handle)
    dll.PdhAddEnglishCounterW.argtypes = handle, wt.LPCWSTR, ct.c_size_t, ct.POINTER(handle)
    dll.PdhCollectQueryData.argtypes = (handle,)
    dll.PdhGetFormattedCounterValue.argtypes = handle, wt.DWORD, wt.LPVOID, ct.POINTER(CounterValue)
    dll.PdhCloseQuery.argtypes = (handle,)
    return dll


class Frequency:
    """Один локальный запрос PDH на всё время обхода, в том числе при повторе без USN."""
    def __init__(self):
        self.counter = None
        self.query = None

    def open(self):
        if os.name != "nt":
            return
        try:
            self.dll = _pdh()
            query, counter = wt.HANDLE(), wt.HANDLE()
            if self.dll.PdhOpenQueryW(None, 0, ct.byref(query)):
                return
            self.query = query
            path = r"\Processor Information(_Total)\% of Maximum Frequency"
            if self.dll.PdhAddEnglishCounterW(query, path, 0, ct.byref(counter)):
                return
            self.counter = counter
            self.dll.PdhCollectQueryData(query)
        except (OSError, AttributeError):
            self.counter = None

    def read(self):
        if self.counter is None:
            return None
        try:
            value = CounterValue()
            if self.dll.PdhCollectQueryData(self.query):
                return None
            # PDH_FMT_DOUBLE | PDH_FMT_NOCAP100. Ноль и ошибки не означают падение частоты.
            if self.dll.PdhGetFormattedCounterValue(self.counter, 0x8200, None, ct.byref(value)):
                return None
            if value.status in (0, 1) and 1 <= value.value <= 1000:
                return round(value.value)
        except OSError:
            self.counter = None
        return None

    def close(self):
        if self.query is not None:
            self.dll.PdhCloseQuery(self.query)
            self.query = self.counter = None


class Resources:
    def __init__(self):
        self.frequency = Frequency()
        self.low = False
        self.critical = False
        self.recovered = self.limited = 0
        self.minimum = self.min_frequency = self.max_frequency = self.busy_frequency = None
        self.streak = self.longest = 0

    @contextmanager
    def observe(self):
        try:
            self.frequency.open()
            self.check_memory(memory_sample())
            yield
        finally:
            self.frequency.close()
            LOG.info("scan resources available_min_mib=%s memory_limited_samples=%d "
                     "frequency_min_pct=%s frequency_max_pct=%s busy_min_pct=%s low_busy_streak=%d",
                     self.minimum, self.limited, self.min_frequency, self.max_frequency,
                     self.busy_frequency, self.longest)

    def check_memory(self, memory):
        self.critical = critical(memory)
        if memory is None:
            self.recovered = 0
        else:
            available, total = memory
            free = available // MIB
            self.minimum = free if self.minimum is None else min(self.minimum, free)
            threshold = low_threshold(total)
            if available <= threshold:
                self.low = True
            if self.low:
                self.recovered = self.recovered + 1 if available >= threshold + 256 * MIB else 0
                if self.recovered >= 5:
                    self.low = False
                    self.recovered = 0
        if self.low:
            self.limited += 1

    def sample(self, load):
        self.check_memory(memory_sample())
        percent = self.frequency.read()
        busy = load is not None and load >= 70
        if percent is not None:
            self.min_frequency = min(self.min_frequency or percent, percent)
            self.max_frequency = max(self.max_frequency or percent, percent)
            if busy:
                self.busy_frequency = min(self.busy_frequency or percent, percent)
        self.streak = self.streak + 1 if busy and percent is not None and percent <= 50 else 0
        self.longest = max(self.longest, self.streak)

    def summary(self):
        return dict(availableMiB=self.minimum, memoryLimited=self.limited,
                    minFrequency=self.min_frequency, maxFrequency=self.max_frequency,
                    busyFrequency=self.busy_frequency, lowBusyStreak=self.longest)
