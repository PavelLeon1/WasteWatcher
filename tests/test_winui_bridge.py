import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zlib

from watcher import winui_bridge as bridge
from watcher.history import History, PROJECT
from watcher.scanning import MIB, Snapshot


class BridgeTests(unittest.TestCase):
    def setUp(self):
        (PROJECT / "tmp").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "history"
        self.db = History(self.directory)
        self.root = PROJECT.anchor

    def snapshot(self, at, free=200, **kwargs):
        return Snapshot(self.root, "1234", at - 5, at, free=free, **kwargs)

    def test_empty_missing_foreign(self):
        self.assertIsNone(bridge.dashboard(self.directory))
        other = self.directory.parent / "missing"
        with self.assertRaises((OSError, ValueError)):
            bridge.dashboard(other)
        self.assertFalse(other.exists())
        with self.db.connection() as conn:
            conn.execute("PRAGMA application_id=123")
        with self.assertRaises(ValueError):
            bridge.dashboard(self.directory)

    def test_read_only_history_selection_and_diagnostics(self):
        self.db.save(self.snapshot(1000, capacity=1000, folders={".": [500, 500, 1]},
                                   extra_allocations={"NTFS": 150}, diagnostic={"at": 999, "drift": 5}))
        self.db.save(self.snapshot(2000, capacity=1000))
        initial = self.db.path.read_bytes()
        latest = bridge.dashboard(self.directory)
        self.assertEqual(len(latest["choices"]), 2)
        old = bridge.dashboard(self.directory, latest["choices"][1]["key"])
        self.assertEqual(old["position"], 1)
        self.assertEqual(old["accounted"], 650)
        self.assertEqual(old["remainder"], 150)
        self.assertTrue(old["extended"])
        self.assertEqual(old["coverage"]["measured"], 500)
        self.assertEqual(old["coverage"]["extras"], [dict(name="NTFS", bytes=150)])
        self.assertTrue(old["coverage"]["windows"]["included"])
        self.assertIn("NTFS", old["details"])
        self.assertIsNone(old["comparison"])
        self.assertEqual([p["at"] for p in old["points"]], [1000])
        self.assertEqual(initial, self.db.path.read_bytes())
        self.assertEqual(json.loads(json.dumps(old)), old)

    def test_reference_is_informational_and_does_not_inflate_coverage(self):
        self.db.save(self.snapshot(1000, capacity=1000, folders={".": [400, 400, 1]}))
        report = dict(volume="1234", capacity=1000, at=900, system=50,
                      ntfs=20, directories=10, streams=30)
        path = self.directory / "volume-4d2.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        data = bridge.dashboard(self.directory)
        self.assertIn("Отдельный замер Windows", data["details"])
        self.assertEqual((data["accounted"], data["remainder"]), (400, 400))
        self.assertFalse(data["extended"])
        self.assertFalse(data["coverage"]["windows"]["included"])
        self.assertEqual(data["coverage"]["windows"]["ntfs"], 20)
        self.assertEqual(data["coverage"]["extras"], [])

    def test_coverage_subsets_and_invalid_extras_are_not_added_twice(self):
        self.db.save(self.snapshot(1000, capacity=1000, folders={".": [500, 500, 1]},
                                   package_bytes=90, extra_allocations={"A": 10, "B": 30},
                                   holes={"Windows": {"access": 1}}))
        data = bridge.dashboard(self.directory)
        parts = data["coverage"]
        self.assertEqual((parts["measured"], parts["windowsApps"], parts["skipped"]), (500, 90, 1))
        self.assertEqual([item["bytes"] for item in parts["extras"]], [30, 10])
        self.assertEqual((data["accounted"], data["remainder"]), (540, 260))
        self.db.save(self.snapshot(2000, capacity=1000, folders={".": [500, 500, 1]},
                                   extra_allocations={"A": 301}))
        data = bridge.dashboard(self.directory)
        self.assertTrue(data["coverage"]["excluded"])
        self.assertEqual(data["coverage"]["extras"], [])
        self.assertEqual((data["accounted"], data["remainder"]), (500, 300))

    def test_expired_key_is_not_silently_substituted(self):
        self.db.save(self.snapshot(1000))
        key = bridge.dashboard(self.directory)["choices"][0]["key"]
        with self.db.connection() as conn:
            conn.execute("DELETE FROM snaps")
        self.db.save(self.snapshot(2000))
        with self.assertRaises(ValueError):
            bridge.dashboard(self.directory, key)

    def test_all_dates_in_index_and_only_two_bodies_unpacked(self):
        for i in range(40):
            self.db.save(self.snapshot(1000 + 60 * i, free=200 - i))
        data = bridge.dashboard(self.directory)
        choices = data["choices"]
        self.assertEqual([item["at"] for item in choices], list(range(3340, 999, -60)))
        with patch.object(bridge.zlib, "decompress", wraps=zlib.decompress) as decompress:
            data = bridge.dashboard(self.directory, choices[2]["key"], compare=choices[37]["key"])
            self.assertEqual(decompress.call_count, 2)
        self.assertEqual(data["comparison"]["change"], 35)
        self.assertEqual(data["compareKey"], choices[37]["key"])
        self.assertEqual(data["comparison"]["start"], 1120)
        self.assertEqual((data["points"][0]["at"], data["points"][-1]["at"]), (1120, 3220))
        self.assertEqual(bridge.dashboard(self.directory, choices[-1]["key"])["position"], 39)

    def test_validate_period_before_unpacking(self):
        self.db.save(self.snapshot(1000))
        self.db.save(self.snapshot(2000))
        end, start = [item["key"] for item in bridge.dashboard(self.directory)["choices"]]
        with patch.object(bridge.zlib, "decompress") as decompress:
            for selection, compare in [(None, start), (start, end), (end, end)]:
                with self.assertRaises(ValueError):
                    bridge.dashboard(self.directory, selection, compare=compare)
            with self.db.connection() as conn:
                conn.execute("DELETE FROM snaps WHERE at=1000")
            with self.assertRaises(bridge.ExpiredSelection):
                bridge.dashboard(self.directory, end, compare=start)
            decompress.assert_not_called()

    def test_sort_by_time_then_id_and_custom_range_over_one_day(self):
        self.db.save(self.snapshot(1000))
        self.db.save(self.snapshot(100000))
        self.db.save(self.snapshot(99999))
        self.db.save(self.snapshot(100000))
        data = bridge.dashboard(self.directory)
        choices = data["choices"]
        self.assertEqual([item["number"] for item in choices], [4, 2, 3, 1])
        self.assertEqual(data["gaps"], 0)
        custom = bridge.dashboard(self.directory, choices[0]["key"], compare=choices[-1]["key"])
        self.assertEqual(custom["gaps"], 1)
        self.assertEqual(custom["points"][0]["at"], 1000)

    def test_capacity_direct_growth_and_holes(self):
        self.db.save(self.snapshot(1000, capacity=1000, folders={
            "A": [90, 90, 1], "A/B": [70, 70, 1], "C": [30, 30, 1], "X/Y": [90, 90, 1]}))
        self.db.save(self.snapshot(2000, free=180, capacity=1100, folders={
            "A": [100, 100, 1], "A/B": [120, 120, 1]}, holes={"X": ["tree:нет доступа"]}))
        result = bridge.dashboard(self.directory)
        diff = result["comparison"]
        self.assertEqual((diff["change"], diff["grown"], diff["shrunk"], diff["residual"]),
                         (120, 60, 30, 90))
        self.assertEqual([i["path"] for i in diff["items"]], ["A/B", "A"])
        self.assertIn("пропуск", result["quality"])

    def test_map_totals_and_other_volumes(self):
        self.db.save(self.snapshot(1000))
        self.db.save(Snapshot(self.root, "different", 1450, 1500))
        self.db.save(self.snapshot(2000, folders={str(i): [i, i, 1] for i in range(1, 21)}))
        data = bridge.dashboard(self.directory)
        self.assertEqual(len(data["choices"]), 2)
        items = data["comparison"]["items"]
        self.assertEqual(len(items), 9)
        self.assertEqual(sum(row["bytes"] for row in items), 210)
        self.assertEqual(items[-1]["bytes"], 78)
        self.assertIsNone(data["capacity"])
        self.assertEqual(data["details"], "")

    def test_timeline_gap_and_recovery(self):
        for at, free in [(100, 5000), (160, 4400), (220, 4200), (280, 5000)]:
            self.db.sample(self.root, "1234", at, free * MIB)
        self.db.save(self.snapshot(600, free=3000 * MIB))
        data = bridge.dashboard(self.directory)
        self.assertEqual(data["gaps"], 1)
        self.assertTrue(data["points"][-1]["gap"])
        self.assertEqual(data["losses"], [dict(
            start=100, detected=160, minimumAt=220, freeBefore=5000 * MIB, freeLow=4200 * MIB,
            bytes=800 * MIB, recovered=280, returnedBytes=800 * MIB,
            beforeKey=None, afterKey=data["choices"][0]["key"])])

    def test_event_pair_encloses_the_actual_minimum_without_unpacking_history(self):
        self.db.save(self.snapshot(100, free=5000 * MIB))
        self.db.sample(self.root, "1234", 160, 4400 * MIB)
        self.db.save(self.snapshot(180, free=4300 * MIB))
        self.db.sample(self.root, "1234", 220, 4200 * MIB)
        self.db.sample(self.root, "1234", 240, 5000 * MIB)
        self.db.save(self.snapshot(280, free=5000 * MIB))
        self.db.save(self.snapshot(320, free=5000 * MIB))
        with patch.object(bridge.zlib, "decompress", wraps=zlib.decompress) as decompress:
            data = bridge.dashboard(self.directory)
            self.assertEqual(decompress.call_count, 2)
        event, = data["losses"]
        keys = [x["key"] for x in data["choices"]]
        self.assertEqual((event["beforeKey"], event["afterKey"]), (keys[3], keys[1]))
        detail = bridge.dashboard(self.directory, event["afterKey"], compare=event["beforeKey"])
        self.assertEqual(detail["comparison"]["scanStart"], 275)
        self.assertEqual(detail["comparison"]["change"], 0)
        self.assertEqual(event["bytes"], 800 * MIB)
        self.assertEqual(event["recovered"], 240)

    def test_snapshot_at_minimum_and_stale_event(self):
        self.db.save(self.snapshot(100, free=5000 * MIB))
        self.db.save(self.snapshot(160, free=4400 * MIB))
        self.db.save(self.snapshot(200, free=4400 * MIB))
        data = bridge.dashboard(self.directory)
        event, = data["losses"]
        self.assertEqual(event["minimumAt"], 160)
        self.assertEqual(event["afterKey"], data["choices"][1]["key"])
        self.assertEqual(event["beforeKey"], data["choices"][2]["key"])
        with self.db.connection() as conn:
            conn.execute("DELETE FROM snaps WHERE at=160")
        with self.assertRaises(bridge.ExpiredSelection):
            bridge.dashboard(self.directory, event["afterKey"], compare=event["beforeKey"])

    def test_event_pair_never_uses_another_volume_or_crosses_a_poll_gap(self):
        self.db.save(self.snapshot(100, free=5000 * MIB))
        self.db.save(Snapshot(self.root, "other", 110, 115, free=4900 * MIB))
        self.db.sample(self.root, "1234", 160, 4000 * MIB)
        self.db.save(self.snapshot(700, free=2000 * MIB))
        data = bridge.dashboard(self.directory)
        event, = data["losses"]
        self.assertEqual((event["start"], event["minimumAt"]), (100, 160))
        self.assertEqual(event["beforeKey"], data["choices"][1]["key"])
        self.assertEqual(event["afterKey"], data["choices"][0]["key"])
        self.assertIsNone(event["recovered"])
        self.assertEqual(data["gaps"], 1)
