import json
from pathlib import Path
import unittest

from watcher import explanations, winui_bridge
from watcher.history import PROJECT
from watcher.scanning import MIB, SHARED, Snapshot


class ExplanationTests(unittest.TestCase):
    def pair(self, old, new, *, root=PROJECT.anchor, change=100, **kwargs):
        def folders(sizes):
            return {key: [size * MIB, size * MIB, 1] for key, size in sizes.items()}

        before = Snapshot(root, "1", 50, 100, capacity=5000 * MIB, free=2000 * MIB,
                          folders=folders(old), extra_allocations=kwargs.get("old_extra", {}))
        after = Snapshot(root, "1", 150, 200, capacity=kwargs.get("capacity", 5000 * MIB),
                         free=(2000 - change) * MIB, folders=folders(new),
                         holes=kwargs.get("holes", {}), extra_allocations=kwargs.get("new_extra", {}))
        comparison = winui_bridge._movements(before, after, sum(new.values()) * MIB)
        detail = comparison["breakdown"]
        self.assertEqual(sum(row["bytes"] for row in detail["groups"]), detail["net"])
        if detail["volume"]:
            self.assertEqual(detail["net"] + detail["outside"], comparison["change"])
        return detail

    def test_many_small_directories_beat_largest_folder_and_cancel_shrinkage(self):
        cache = "Users/PrivateName/AppData/Local/Google/Chrome/User Data/Default/Cache"
        old = {cache + "/old": 50}
        new = {cache + f"/fragment{i}": 10 for i in range(20)}
        new["Windows/SoftwareDistribution/Download/abc"] = 80
        detail = self.pair(old, new, change=230)
        self.assertEqual(detail["groups"], [
            dict(name="Кэш Google Chrome", bytes=150 * MIB),
            dict(name="Загрузки обновлений Windows", bytes=80 * MIB)])
        self.assertEqual(detail["outside"], 0)
        self.assertNotIn("PrivateName", json.dumps(detail, ensure_ascii=False))
        self.assertNotIn("fragment", json.dumps(detail))

    def test_nested_direct_bytes_and_moved_files(self):
        detail = self.pair({"Users/x/Downloads/old": 80}, {
            "Users/x/Downloads": 40, "Users/x/Downloads/new": 40,
            "Windows/Temp": 12, "Windows/Temp/sub": 8}, change=20)
        self.assertEqual(detail["groups"], [dict(name="Временные файлы", bytes=20 * MIB)])

    def test_partial_coverage_and_no_extrapolation(self):
        detail = self.pair({}, {"Windows/Temp": 800, "Users/x/Downloads": 10},
                           holes={"Windows": {"tree:нет доступа": 1}})
        self.assertTrue(detail["partial"])
        self.assertEqual(detail["outside"], 90 * MIB)
        self.assertEqual(detail["groups"], [dict(name="Папка загрузок", bytes=10 * MIB)])

    def test_shared_files_do_not_get_an_application_label(self):
        detail = self.pair({SHARED: 10}, {SHARED: 42}, change=32)
        self.assertEqual(detail["groups"], [dict(name="Общие файлы", bytes=32 * MIB)])

    def test_only_matching_valid_closed_categories(self):
        old = {"Файл подкачки": 100 * MIB, "Журналы событий Windows": 10 * MIB}
        new = {"Файл подкачки": 160 * MIB, "Резерв тома": 90 * MIB}
        detail = self.pair({}, {}, old_extra=old, new_extra=new)
        self.assertTrue(detail["estimates"])
        self.assertEqual(detail["groups"], [dict(name="Файл подкачки", bytes=60 * MIB)])
        self.assertEqual(detail["outside"], 40 * MIB)
        invalid = self.pair({}, {}, old_extra=old, new_extra={"Файл подкачки": 6000 * MIB})
        self.assertEqual(invalid["groups"], [])
        self.assertFalse(invalid["estimates"])

    def test_capacity_change_and_folder_scope(self):
        detail = self.pair({}, {}, capacity=4900 * MIB)
        self.assertEqual(detail["capacityDelta"], -100 * MIB)
        self.assertEqual(detail["outside"], 0)
        self.assertEqual(detail["freeLoss"], 100 * MIB)
        detail = self.pair({}, {".": 75}, root=str(Path(PROJECT.anchor) / "Windows" / "Temp"))
        self.assertFalse(detail["volume"])
        self.assertIsNone(detail["outside"])
        self.assertEqual(detail["groups"][0]["name"], "Временные файлы")
        self.assertIsNone(self.pair({}, {}, capacity=None)["capacityDelta"])

    def test_temporary_pagefile_spike_is_not_attributed_to_either_period(self):
        ordinary = Snapshot(PROJECT.anchor, "1", 1, capacity=20000*MIB, free=8000*MIB,
                            extra_allocations={"Файл подкачки": 4352*MIB})
        spike = Snapshot(PROJECT.anchor, "1", 2, capacity=20000*MIB, free=8000*MIB,
                         free_min=4407*MIB, free_max=8000*MIB,
                         extra_allocations={"Файл подкачки": 7945*MIB})
        for before, after in ((ordinary, spike), (spike, ordinary)):
            detail = winui_bridge._movements(before, after, 0)["breakdown"]
            self.assertFalse(detail["groups"])
            self.assertEqual(detail["outside"], 0)
            self.assertFalse(detail["estimates"])

    def test_recovery_is_capped_and_never_inferred_across_gap(self):
        def timeline(end, free):
            return winui_bridge._timeline([(0, 900 * MIB), (60, 200 * MIB), (end, free * MIB)], [])["losses"][0]

        self.assertEqual(timeline(120, 1100)["returnedBytes"], 700 * MIB)
        self.assertEqual(timeline(120, 835)["returnedBytes"], 635 * MIB)
        self.assertIsNone(timeline(120, 810)["returnedBytes"])
        self.assertIsNone(timeline(500, 900)["returnedBytes"])

    def test_cache_names_are_contextual(self):
        for path, label in [
            ("Users/u/AppData/Local/Microsoft/Edge/User Data/Profile 2/Code Cache/js", "Кэш Microsoft Edge"),
            ("Users/u/AppData/Local/Mozilla/Firefox/Profiles/xxx/cache2", "Кэш Firefox"),
            ("Users/u/Downloads/Chrome/Cache", "Папка загрузок"),
            ("Users/u/AppData/Local/Google/Chrome/User Data/Default", "Данные приложений"),
            ("Projects/Windows/SoftwareDistribution/Download", "Прочие папки"),
            ("$Recycle.Bin/sid", "Корзина"),
        ]:
            with self.subTest(path=path):
                self.assertEqual(explanations.category((), path), label)
