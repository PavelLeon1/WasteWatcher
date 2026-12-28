import os
import stat
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from watcher import platform_io, scanning


class ScanCoverageTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows directory metadata")
    def test_volume_fast_path_rechecks_each_ancestor_and_rejects_replacement(self):
        chain = (Path("C:/"), Path("C:/base"), Path("C:/base/child"))
        directory = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x10)
        for flags, tag, reason in [
                (0x410, 0xA0000003, "точка подключения или перенаправления каталога"),
                (0x410, 0xA000000C, "символическая ссылка"),
                (0x410, 0x9000001A, "объект облачной синхронизации"),
                (0x1010, 0, "данные помечены как недоступные локально (OFFLINE)"),
                (0x400010, 0, "загрузка при обращении к данным")]:
            changed = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=flags, st_reparse_tag=tag)
            with (patch.object(platform_io, "drive_type", return_value=3),
                  patch.object(os, "lstat", side_effect=[directory]*4 + [changed]) as check):
                self.assertIs(platform_io.check_directory_chain(chain, volume_scan=True), directory)
                with self.assertRaises(platform_io.ExcludedDirectory) as error:
                    platform_io.check_directory_chain(chain, volume_scan=True)
                self.assertEqual(error.exception.reason, reason)
                self.assertEqual([x.args[0] for x in check.call_args_list],
                                 [str(p) for p in chain + chain[:2]])

    @unittest.skipUnless(os.name == "nt", "Windows directory metadata")
    def test_volume_fast_path_ambiguous_ea_denied_and_remote(self):
        path = Path("C:/base")
        info = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x40010)
        with (patch.object(platform_io, "drive_type", return_value=3) as drive,
              patch.object(os, "lstat", return_value=info) as check,
              patch.object(platform_io, "listed_attributes", side_effect=[0x10, 0x40010, PermissionError()])):
            self.assertIs(platform_io.check_directory_chain((path,), volume_scan=True), info)
            with self.assertRaises(platform_io.ExcludedDirectory):
                platform_io.check_directory_chain((path,), volume_scan=True)
            with self.assertRaises(PermissionError):
                platform_io.check_directory_chain((path,), volume_scan=True)
            drive.return_value = 4
            with self.assertRaises(ValueError):
                platform_io.check_directory_chain((path,), volume_scan=True)
            self.assertEqual(check.call_count, 3)

    def test_metadata_reasons_are_specific_without_requiring_targets(self):
        cases = (
            (stat.S_IFLNK, 0, 0, "символическая ссылка"),
            (stat.S_IFREG, 0x400, 0xA000000C, "символическая ссылка"),
            (stat.S_IFDIR, 0x400, 0xA0000003, "точка подключения или перенаправления каталога"),
            (stat.S_IFDIR, 0x40000 | 0x400, 0x9000001A, "загрузка при открытии"),
            (stat.S_IFREG, 0x400000 | 0x1000, 0, "загрузка при обращении к данным"),
            (stat.S_IFREG, 0x1000, 0, "данные помечены как недоступные локально (OFFLINE)"),
            (stat.S_IFREG, 0x400, 0x9000001A, "объект облачной синхронизации"),
            (stat.S_IFREG, 0x400, 0x9000F01A, "объект облачной синхронизации"),
            (stat.S_IFREG, 0x400, 0x80000015, "объект-заполнитель Windows"),
            (stat.S_IFREG, 0x400, 0x80000017, "особый объект файловой системы Windows (reparse point)"),
            (stat.S_IFDIR, 0x400, 0, "особый объект файловой системы Windows (reparse point)"),
            (stat.S_IFREG, 0x800, 0, None),  # Compression by itself isn't indirect.
        )
        for mode, flags, tag, reason in cases:
            with self.subTest(mode=mode, flags=flags, tag=tag):
                info = SimpleNamespace(st_mode=mode, st_file_attributes=flags, st_reparse_tag=tag)
                self.assertEqual(platform_io.indirect_reason(info), reason)
                self.assertIs(platform_io.indirect(info), reason is not None)
                if reason:
                    self.assertIn(reason, platform_io.INDIRECT_REASONS)

    def test_lstat_does_not_confuse_extended_attributes_with_recall(self):
        path = Path("test")
        info = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x40010)
        with patch.object(platform_io, "os", SimpleNamespace(name="nt")):
            with patch.object(platform_io, "listed_attributes", return_value=0x10) as listed:
                self.assertIsNone(platform_io.indirect_reason(info, path=path))
                listed.assert_called_once_with(path)
                listed.return_value = 0x40010
                self.assertEqual(platform_io.indirect_reason(info, path=path), "загрузка при открытии")
                listed.return_value = 0
                self.assertEqual(platform_io.indirect_reason(info, path=path), "путь изменился во время обхода")
                listed.reset_mock()
                info.st_file_attributes |= 0x1000
                self.assertIn("OFFLINE", platform_io.indirect_reason(info, path=path))
                listed.assert_not_called()

    def test_scan_groups_skipped_files_and_never_opens_indirect_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "scan"
            root.mkdir()
            regular = root / "regular"
            regular.write_bytes(b"ordinary local data")
            with os.scandir(root) as entries:
                real_entry = next(entries)

            def indirect_entry(name, mode, flags, tag=0):
                metadata = SimpleNamespace(
                    st_mode=mode, st_file_attributes=flags, st_reparse_tag=tag,
                )
                return SimpleNamespace(path=str(root / name), name=name, stat=Mock(return_value=metadata))

            skipped = [
                indirect_entry("file-a", stat.S_IFREG, 0x400000),
                indirect_entry("file-b", stat.S_IFREG, 0x400000),
                indirect_entry("folder-a", stat.S_IFDIR, 0x400, 0xA0000003),
                indirect_entry("folder-b", stat.S_IFDIR, 0x400, 0x9000101A),
            ]

            @contextmanager
            def list_root(path):
                self.assertEqual(Path(path), root, "attempted to traverse an excluded branch")
                yield iter([*skipped, real_entry])

            with (patch.object(scanning.os, "scandir", list_root),
                  patch.object(scanning, "file_measure", wraps=scanning.file_measure) as measure):
                snap = scanning.scan(root, root.with_name("private"))
            self.assertEqual(measure.call_count, 1)
            self.assertEqual(Path(measure.call_args.args[0]), regular)
            for entry in skipped:
                entry.stat.assert_called_once_with(follow_symlinks=False)
            self.assertEqual(set(snap.folders), {"."})
            self.assertEqual(snap.folders["."][2], 1)
            self.assertEqual(snap.holes, {
                ".": {"files:загрузка при обращении к данным": 2},
                "folder-a": {"tree:точка подключения или перенаправления каталога": 1},
                "folder-b": {"tree:объект облачной синхронизации": 1},
            })

    def test_revalidated_directory_reports_specific_reason_without_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "scan"
            child = root / "subfolder"
            child.mkdir(parents=True)
            orig_scandir, orig_lstat = os.scandir, Path.lstat

            def directory_became_indirect(path):
                if path == child:
                    return SimpleNamespace(
                        st_mode=stat.S_IFDIR, st_file_attributes=0x400, st_reparse_tag=0x9000401A,
                    )
                return orig_lstat(path)

            def no_child_scan(path):
                self.assertNotEqual(path, child)
                return orig_scandir(path)

            with (patch.object(Path, "lstat", directory_became_indirect),
                  patch.object(scanning.os, "scandir", no_child_scan)):
                snap = scanning.scan(root, root.with_name("private"))
            self.assertEqual(snap.holes, {"subfolder": {"tree:объект облачной синхронизации": 1}})

    def test_file_changed_after_enumeration_is_not_an_unknown_os_error(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "scan"
            root.mkdir()
            (root / "file").touch()
            with patch.object(scanning, "file_measure",
                              side_effect=platform_io.ChangedFile("файл изменился во время обхода")):
                snap = scanning.scan(root, root.with_name("private"))
            self.assertEqual(snap.holes, {".": {"files:файл изменился во время обхода": 1}})


if __name__ == "__main__":
    unittest.main()
