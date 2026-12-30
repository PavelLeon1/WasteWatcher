import ctypes as ct
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from watcher import accounting as acc, platform_io as io
from watcher.history import History, PROJECT
from watcher.scanning import Snapshot, compare
from watcher.views import volume_breakdown, volume_details, volume_extras


class AccountingTests(unittest.TestCase):
    def setUp(self):
        (PROJECT / "tmp").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=PROJECT / "tmp")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = Path(self.base.anchor)
        self.snap = Snapshot(self.base.anchor, "1234", 1, 2, free=200, capacity=1000,
                             folders={".": [500, 500, 1]}, extra_allocations={"X": 150})

    def test_reserved_is_counted_once_only_with_consistent_units(self):
        info = acc.DiskSpace(total=100, available=20, used=70, reserved=10,
                             storage_reserve=3, sectors=8, sector_bytes=512)
        self.assertEqual(info.balance(), (409600, 81920, 40960))
        info.pool_unavailable = 1
        self.assertIsNone(info.balance())
        info.pool_unavailable = 0
        info.used += 1
        self.assertIsNone(info.balance())

    def test_directory_record_bounds(self):
        self.assertEqual(ct.sizeof(acc.DirectoryEntry), 104)
        buf = ct.create_string_buffer(112)
        row = acc.DirectoryEntry.from_buffer(buf)
        row.name_bytes = 4
        buf[104:108] = "Яa".encode("utf-16-le")
        self.assertEqual(next(acc.directory_records(buf))[0], "Яa")
        for row.name_bytes, row.next in ((3, 0), (10, 0), (4, 100), (4, 1000), (4, 109)):
            with self.assertRaises(ValueError):
                list(acc.directory_records(buf))

    @unittest.skipUnless(os.name == "nt", "Windows directory metadata")
    def test_directory_allocation_for_denied_name_only(self):
        target = self.base / "Проверка.bin"
        target.write_bytes(b"a" * 12345)
        (self.base / "folder").mkdir()
        root, info = io.checked_directory(self.base)
        length, size, (file_id, _) = io.file_measure(target, target.stat())
        chain = (*reversed(root.parents), root)
        actual = acc.directory_allocations(chain, info, {target.name: length, "folder": 0})
        self.assertEqual(actual, {target.name: (file_id, size)})
        self.assertFalse(acc.directory_allocations(chain, info, {target.name: length+1}))
        self.assertEqual(acc.directory_allocations(chain, info, {target.name: file_id}, by_id=True), actual)
        self.assertFalse(acc.directory_allocations(chain, info, {target.name: file_id+1}, by_id=True))

    def test_deduplicate_all_ids_and_discard_conflicts(self):
        records = {}
        found = {"a": (1, 10), "b": (1, 10), "c": (2, 20), "d": (3, 30),
                 "e": (4, 40), "f": (4, 41)}
        with patch.object(acc, "directory_allocations", return_value=found):
            acc.add_denied(records, ".", None, None, {})
        self.assertEqual(acc.unique_allocations(records, iter([(2, 20)]), {3: []}),
                         {"Прочие закрытые файлы": 10})

    def test_refresh_only_root_system_files_and_preserve_deduplication(self):
        found = {"PAGEFILE.sys": (1, 7945), "swapfile.sys": (2, 16), "other": (3, 10)}
        records = {1: ("Файл подкачки", 7945), 2: ("Файл swapfile.sys", 16), 3: ("other", 10)}
        updated = {"PAGEFILE.sys": (1, 4352), "swapfile.sys": (2, 16)}
        with patch.object(acc, "directory_allocations", return_value=updated) as read:
            self.assertTrue(acc.refresh_system_files(records, self.root, None, found))
            read.assert_called_once_with((self.root,), None, {"PAGEFILE.sys": 1, "swapfile.sys": 2}, by_id=True)
        self.assertEqual(records[1], ("Файл подкачки", 4352))
        self.assertEqual(acc.unique_allocations(records, [(2, 16)], {}), {"Файл подкачки": 4352, "other": 10})

    def test_refresh_drops_stale_size_after_failure_replacement_or_conflict(self):
        for result in [{}, {"pagefile.sys": (2, 2)}, PermissionError(), ValueError()]:
            records = {1: ("Файл подкачки", 5)}
            with patch.object(acc, "directory_allocations", side_effect=[result]):
                self.assertFalse(acc.refresh_system_files(records, self.root, None, {"pagefile.sys": (1, 5)}))
                self.assertEqual(acc.unique_allocations(records, [], {}), {})
        found = {"pagefile.sys": (1, 5)}
        with patch.object(acc, "directory_allocations", return_value=found):
            self.assertFalse(acc.refresh_system_files({1: None}, self.root, None, found))

    @unittest.skipUnless(os.name == "nt", "Windows package inventory")
    def test_only_direct_children_and_unavailable_inventory(self):
        root = Path(os.environ["ProgramFiles"]) / "WindowsApps"
        paths = [root/"P", root/"P", root/"P"/"other", root.parent/"other", root/".."]
        result = subprocess.CompletedProcess([], 0, stdout="\n".join(map(str, paths)).encode())
        with patch.object(subprocess, "run", return_value=result) as run:
            self.assertEqual(acc.package_paths(root.parent), [])
            run.assert_not_called()
            self.assertEqual(acc.package_paths(root), [root/"P"])
            run.side_effect = subprocess.TimeoutExpired("powershell", 10)
            self.assertEqual(acc.package_paths(root), [])

    def test_old_period_and_extra_size_do_not_create_folder_growth(self):
        db = History(self.base / "data")
        snap = self.snap
        db.save(snap)
        read = db.load(1)
        self.assertEqual(volume_breakdown(read, 500)[0], 150)
        self.assertIn("81.2 %", volume_breakdown(read, 500)[1])
        snap.extra_allocations = {}
        self.assertEqual(compare(snap, read), [])
        self.assertEqual(volume_breakdown(snap, 500)[0], 300)
        for value in (301, -5):
            read.extra_allocations = {"X": value}
            self.assertEqual(volume_extras(read, 500), {})
            self.assertEqual(volume_breakdown(read, 500)[0], 300)
        read.root = str(self.base)
        self.assertEqual(volume_breakdown(read, 500), (0, ""))

    def test_dated_reference_is_optional_and_bound_to_volume_and_capacity(self):
        db = History(self.base / "data")
        path = db.directory / "volume-reference.json"
        snap = self.snap
        self.assertIsNone(db.volume_reference(snap))
        ref = dict(volume="1234", at=int(time.time()), capacity=1000, shadow=90,
                   shadow_used=75, system=95, ntfs=20, directories=5, streams=2)
        path.write_text(json.dumps(ref))
        result = db.volume_reference(snap)
        self.assertEqual(result, ref)
        self.assertIn("Остаток — 150 Б", volume_details(snap, 500, 150, result))
        for change in (dict(volume="567"), dict(capacity=123), dict(shadow=96), dict(shadow_used=100)):
            path.write_text(json.dumps(ref | change))
            self.assertIsNone(db.volume_reference(snap))
        path.write_text("{")
        self.assertIsNone(db.volume_reference(snap))
