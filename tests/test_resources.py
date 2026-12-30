import os
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

from watcher import monitor, resources, scanning, usn
from watcher.resources import MIB


class ResourceTests(unittest.TestCase):
    def test_critical_at_start_and_during_walk(self):
        for value in (0, 12, 256):
            low = value*MIB, 8000*MIB
            with (patch.object(resources.Frequency, "open"),
                  patch.object(resources, "memory_sample", return_value=low)):
                pace = scanning.BackgroundPace(threading.Event(), "auto")
                with self.assertRaises(scanning.MemoryPressure), pace.observe():
                    self.fail("Started while critically low")
            with (patch.object(resources.Frequency, "open"),
                  patch.object(resources, "memory_sample", side_effect=[(1500*MIB, 8000*MIB), low])):
                pace = scanning.BackgroundPace(threading.Event(), "auto")
                with pace.observe(), self.assertRaises(scanning.MemoryPressure):
                    pace._update_budget((0, 0, True))

    def test_deferred_scan_releases_cache_and_requires_stable_recovery(self):
        target = monitor._Target(Path("C:/"))
        target.cache.last = object()
        target.cache.checkpointed = True
        job = Future()
        job.set_exception(scanning.MemoryPressure())
        gate = resources.MemoryGate()
        note = Mock()
        target.complete(job, 0, note, gate)
        note.assert_called_once_with(target, monitor.MEMORY_WAIT)
        self.assertEqual(target.queued, 0)
        self.assertIsNone(target.cache.last)
        self.assertTrue(target.cache.restore_pending)
        values = [512, None, 512, 511, 512, 512, 512]
        with patch.object(resources, "memory_sample", side_effect=[
                (x*MIB, 8000*MIB) if x else None for x in values]) as read:
            for now in range(21):
                self.assertFalse(gate.ready(now))
            self.assertTrue(gate.ready(21))
            self.assertEqual(read.call_count, 7)

    def test_low_memory_before_scheduling(self):
        gate = resources.MemoryGate()
        with patch.object(resources, "memory_sample", return_value=(256*MIB, 8000*MIB)):
            self.assertFalse(gate.ready(0))
            self.assertFalse(gate.ready(60))
        with patch.object(resources, "memory_sample", return_value=None):
            self.assertFalse(gate.ready(63))
            self.assertTrue(resources.MemoryGate().ready(63))

    def test_threshold_bounds_and_recovery(self):
        for total, threshold in ((2048, 512), (8000, 800), (32768, 1024)):
            self.assertEqual(resources.low_threshold(total * MIB), threshold * MIB)
        readings = [800, 900, 1056, 1056, None, 1056, 1055, 1056, 1056, 1056, 1056, 1056]
        for mode in ("auto", "adaptive", "quiet"):
            ram = [None if n is None else (n * MIB, 8000 * MIB) for n in readings]
            with (patch.object(resources, "memory_sample", side_effect=ram),
                  patch.object(resources.Frequency, "open"),
                  patch.object(scanning, "load_sample", return_value=(0, 0, True))):
                pace = scanning.BackgroundPace(threading.Event(), mode)
                pace.cores = 8
                with pace.observe():
                    for i in range(1, len(readings)):
                        self.assertEqual(pace.budget, .20)
                        pace._update_budget((90*i, 100*i, True))
                    self.assertEqual(pace.resources.minimum, 800)
                    self.assertEqual(pace.resources.limited, 11)
                    self.assertFalse(pace.resources.low)
                    self.assertEqual(pace.budget, {"auto": 1, "adaptive": .75, "quiet": .25}[mode])

    def test_memory_recovery_does_not_override_busy_cpu(self):
        with (patch.object(resources, "memory_sample", side_effect=[(377*MIB, 8000*MIB)] + [(1400*MIB, 8000*MIB)]*5),
              patch.object(resources.Frequency, "open"),
              patch.object(scanning, "load_sample", return_value=(0, 0, True))):
            pace = scanning.BackgroundPace(threading.Event(), "auto")
            with pace.observe():
                for i in range(1, 6):
                    pace._update_budget((5*i, 100*i, True))
                self.assertFalse(pace.resources.low)
                self.assertEqual(pace.resources.minimum, 377)
                self.assertTrue(pace.overloaded)
                self.assertEqual(pace.budget, .2)

    def test_low_frequency_needs_consecutive_valid_busy_samples(self):
        a = resources.Resources()
        with (patch.object(resources, "memory_sample", return_value=None),
              patch.object(a.frequency, "read", side_effect=[8, 9, 10, None, 50, 37, 17, 103, 27, 24])):
            for load in [3, 69, 70, 99, 70, 85, 95, 98, 97, None]:
                a.sample(load)
        self.assertEqual(a.summary(), dict(availableMiB=None, memoryLimited=0, minFrequency=8,
                                           maxFrequency=103, busyFrequency=10, lowBusyStreak=3))
        self.assertFalse(a.low)

    def test_release_only_saved_cache(self):
        cache = usn.Cache()
        cache.last = object()
        cache.restore_pending = False
        cache.release_saved()
        self.assertIsNotNone(cache.last)
        self.assertFalse(cache.restore_pending)
        cache.checkpointed = True
        cache.release_saved()
        self.assertIsNone(cache.last)
        self.assertTrue(cache.restore_pending)
        self.assertFalse(cache.checkpointed)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_unavailable_or_invalid_measurement(self):
        with patch.object(resources, "_memory", return_value=False):
            self.assertIsNone(resources.memory_sample())
        with patch.object(resources, "_pdh", side_effect=OSError()):
            a = resources.Resources()
            with a.observe():
                a.sample(99)
                self.assertIsNone(a.min_frequency)
        with patch.object(resources, "_pdh") as factory:
            dll = factory.return_value
            dll.PdhOpenQueryW.return_value = dll.PdhAddEnglishCounterW.return_value = 0
            dll.PdhCollectQueryData.return_value = 0
            f = resources.Frequency()
            f.open()
            try:
                for status, value, expected in [(0, 0, None), (2, 15, None), (0, float("nan"), None),
                                                (1, 56.9, 57), (0, 120, 120)]:
                    def collect(handle, flags, kind, output):
                        output._obj.status, output._obj.value = status, value
                        return 0
                    dll.PdhGetFormattedCounterValue.side_effect = collect
                    self.assertEqual(f.read(), expected)
            finally:
                f.close()
            dll.PdhCloseQuery.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_cancel_releases_query_even_if_counter_missing(self):
        with patch.object(resources, "_pdh") as factory:
            dll = factory.return_value
            dll.PdhOpenQueryW.return_value = 0
            dll.PdhAddEnglishCounterW.return_value = 1
            with self.assertRaises(scanning.Cancelled), resources.Resources().observe():
                raise scanning.Cancelled()
            dll.PdhCloseQuery.assert_called_once()
