import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from watcher.drops import DROP, DropWindow
from watcher.history import History, PROJECT
from watcher.monitor import monitor
from watcher.scanning import MIB
from watcher.views import observation_summary


class DropTest(unittest.TestCase):
    def test_december_spikes_above_snapshot_baseline(self):
        for values in ((60356, 67643, 64170, 66918, 67760), (67466, 69185, 67719, 69183)):
            with self.subTest(values=values):
                points = [(60 * i, n * MIB) for i, n in enumerate(values)]
                window = DropWindow()
                events = [window.observe(*p) for p in points]
                self.assertEqual(sum(bool(new) for new, _ in events), 1)
                self.assertIsNotNone(events[2][0])
                self.assertIs(events[-1][1], events[2][0])
                self.assertIn("1 из 1", observation_summary(points)[1])

    def test_cumulative_threshold_jitter_recovery_and_next_event(self):
        window = DropWindow()
        for i in range(5):
            self.assertEqual(window.observe(i * 60.03, (1000 - 100*i)*MIB), (None, None))
        event, _ = window.observe(300.15, 488*MIB)
        self.assertEqual(event.loss, DROP)
        self.assertEqual(window.observe(360, 400*MIB), (None, None))
        self.assertEqual(window.observe(420, 939*MIB), (None, None))
        self.assertIs(window.observe(480, 940*MIB)[1], event)
        self.assertEqual(event.loss, 600*MIB)
        self.assertIsNotNone(window.observe(540, 400*MIB)[0])

    def test_stale_peak_gap_clock_rollback_and_sustained_loss(self):
        for points in ([(0, 1000), (150, 750), (306, 480)],
                       [(0, 1000), (181, 400)], [(60, 1000), (0, 400)]):
            window = DropWindow()
            for t, n in points:
                self.assertEqual(window.observe(t, n*MIB), (None, None))
        window = DropWindow()
        window.observe(0, DROP)
        self.assertIsNotNone(window.observe(60, 0)[0])
        for at in range(120, 600, 60):
            self.assertEqual(window.observe(at, 0), (None, None))
        self.assertEqual(window.observe(600, DROP), (None, None))

    def simulate(self, values, *, switch_at=None, finish_at=3):
        # Exercise the actual scheduler and SQLite writes using a virtual clock.
        (PROJECT / "tmp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=PROJECT / "tmp") as name:
            root = Path(name) / "area"
            root.mkdir()
            history = History(root.parent / "history")
            clock = SimpleNamespace(now=0)
            clock.monotonic = lambda: clock.now
            clock.time = lambda: 1700000000 + clock.now
            stop = Mock()
            stop.is_set.side_effect = lambda: clock.now >= 60 * len(values)
            calls = []
            first = Future()

            def wait(delay):
                clock.now += delay
                if clock.now >= finish_at and not first.done():
                    first.set_result(SimpleNamespace(free=space(root)))

            def space(_):
                return values[int(clock.now // 60)] * MIB

            def submit(*args):
                calls.append(clock.now)
                if len(calls) == 1:
                    return first
                future = Future()
                future.set_result(SimpleNamespace(free=space(root)))
                return future

            def check(path):
                volume = 2 if switch_at is not None and clock.now >= switch_at else 1
                return path, SimpleNamespace(st_dev=volume, st_ino=5)

            stop.wait.side_effect = wait
            with (patch("watcher.monitor.time", clock), patch("watcher.monitor.space", space),
                  patch("watcher.monitor.checked_directory", check),
                  patch("watcher.monitor.ChangeSignal", return_value=None),
                  patch("watcher.monitor.ThreadPoolExecutor") as pool,
                  self.assertLogs("wastewatcher", "INFO") as logs):
                pool.return_value.submit.side_effect = submit
                monitor(history, root, stop)
            with history.connection() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM samples").fetchone()[0], len(values))
            return calls, "\n".join(logs.output)

    def test_dip_after_freeing_space_starts_one_early_scan(self):
        values = [1000]*6 + [4000, 3000] + [3000]*8
        calls, log = self.simulate(values)
        self.assertEqual(calls, [0, 420])
        self.assertEqual(log.count("scan triggered by rapid drop"), 1)
        self.assertNotIn("area", log)

    def test_cooldown_and_return_before_eligible(self):
        self.assertEqual(self.simulate([1000, 4000, 3000] + [3000]*6)[0], [0, 360])
        calls, log = self.simulate([1000, 4000, 3000] + [4000]*6)
        self.assertEqual(calls, [0])
        self.assertIn("space recovered", log)

    def test_no_overlapping_scans_or_cross_volume_drops(self):
        values = [1000]*6 + [4000, 3000] + [3000]*8
        self.assertEqual(self.simulate(values, finish_at=480)[0], [0])
        calls, log = self.simulate(values, switch_at=420)
        self.assertEqual(calls, [0, 420])
        self.assertNotIn("space drop", log)
