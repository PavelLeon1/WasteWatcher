import os
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from watcher import platform_io
from watcher.history import History, PROJECT
from watcher.scanning import MIB, SHARED, LinkCoverage, compare, scan, subtree_sizes
from watcher.views import folder_changes, link_notice


class MetadataTests(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "drive"
        self.root.mkdir()
        # The permanent exclusion of our own database used to hide all links.
        self.db = History(self.root / "state")

    def capture(self):
        snap = self.db.capture(self.root)
        return self.db.load(self.db.index(self.root, snap.volume)[-1][0])

    @unittest.skipUnless(os.name == "nt", "Windows directory metadata")
    def test_ea_directory_and_ancestor_verified_by_enumeration(self):
        parent = self.root / "local"
        folder = parent / "child"
        folder.mkdir(parents=True)
        (folder / "test").write_bytes(b"x" * 8192)
        original = Path.lstat

        def with_ea(path):
            info = original(path)
            if path != parent:
                return info
            return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev,
                                   st_file_attributes=info.st_file_attributes | 0x40000)

        with patch.object(Path, "lstat", with_ea):
            self.assertEqual(platform_io.checked_root(folder), folder)
            snapshot = self.capture()
            self.assertEqual(snapshot.folders["local/child"][2], 1)
            self.assertNotIn("local", snapshot.holes)
            with patch.object(platform_io, "listed_attributes", return_value=0x40010):
                with self.assertRaises(ValueError):
                    platform_io.checked_root(folder)
                self.assertNotIn("local/child", self.capture().folders)
            with patch.object(platform_io, "listed_attributes", side_effect=PermissionError()):
                self.assertIn("tree:нет доступа", self.capture().holes["local"])

    def test_enumerated_placeholders_still_blocked(self):
        for flag in (0x40000, 0x400000, 0x1000, 0x400):
            for mode in (stat.S_IFDIR, stat.S_IFREG):
                item = SimpleNamespace(st_mode=mode, st_file_attributes=flag)
                self.assertTrue(platform_io.indirect(item))
                if flag != 0x40000:
                    self.assertTrue(platform_io.indirect(item, path=self.root))

    @unittest.skipUnless(os.name == "nt", "Windows file metadata")
    def test_ea_from_handle_does_not_hide_measured_file(self):
        path = self.root / "data"
        path.write_bytes(b"test" * 4096)
        original = platform_io.by_handle

        def with_ea(handle, result):
            ok = original(handle, result)
            result._obj.attrs |= 0x40000
            return ok

        with patch.object(platform_io, "by_handle", with_ea):
            self.assertEqual(self.capture().folders["."][0], 16384)

    def test_link_transitions_and_growth_after_sqlite_reload(self):
        a = self.root / "A"
        b = self.root / "B"
        a.mkdir()
        b.mkdir()
        source = a / "file"
        source.write_bytes(b"x" * (4 * MIB))
        first = self.capture()
        os.link(source, a / "alias")
        second = self.capture()
        self.assertEqual(compare(first, second), [])
        self.assertEqual(folder_changes(first, second)[2], {})
        os.link(source, b / "another")
        third = self.capture()
        self.assertEqual(compare(first, third), [])
        self.assertEqual(compare(second, third), [])
        self.assertEqual(len(third.hard_links[0][2:]), 2)
        self.assertEqual(subtree_sizes(third)["."], 4 * MIB)
        with source.open("ab") as stream:
            stream.write(b"x" * (4 * MIB))
        grown = self.capture()
        for before in (first, second, third):
            self.assertEqual(compare(before, grown), [(SHARED, 4*MIB, 8*MIB, 4*MIB)])
            self.assertEqual(folder_changes(before, grown)[2]["."], [4*MIB, 0])
        # Leave just one name in a different directory.
        (a / "alias").unlink()
        source.unlink()
        single = self.capture()
        self.assertEqual(compare(grown, single), [])
        self.assertEqual(compare(single, second), [(SHARED, 8*MIB, 4*MIB, -4*MIB)])

    def test_loss_of_access_only_excludes_affected_ids(self):
        closed = self.root / "closed"
        closed.mkdir()
        for folder in (closed, self.root):
            (folder / "a").write_bytes(b"x" * 65536)
            os.link(folder / "a", folder / "b")
        first = self.capture()
        with (self.root / "a").open("ab") as stream:
            stream.write(b"x" * 65536)
        real_scan = os.scandir

        def denied(path):
            if Path(path) == closed:
                raise PermissionError()
            return real_scan(path)

        with patch("watcher.scanning.os.scandir", denied):
            last = scan(self.root, self.db.directory)
        coverage = LinkCoverage()
        _, direct, movement = folder_changes(first, last, coverage=coverage)
        self.assertEqual(coverage.excluded_before, 65536)
        self.assertEqual(coverage.excluded_after, 0)
        self.assertIn("64.0 КиБ", link_notice(coverage))
        self.assertEqual(direct, {SHARED: (65536, 131072)})
        self.assertEqual(movement["."], [65536, 0])
        self.assertEqual(compare(last, first), [(SHARED, 131072, 65536, -65536)])
        legacy = replace(first, single_index=None, hard_links=[])
        old_coverage = LinkCoverage()
        folder_changes(legacy, last, coverage=old_coverage)
        self.assertTrue(old_coverage.legacy)
        self.assertIn("старом снимке", link_notice(old_coverage))

    def test_mixed_folder_changes_and_unrelated_skip(self):
        folder = self.root / "other"
        folder.mkdir()
        (self.root / "regular").write_bytes(b"x" * 8192)
        (folder / "new-link").write_bytes(b"x" * 16384)
        first = self.capture()
        os.link(folder / "new-link", self.root / "alias")
        (self.root / "added").write_bytes(b"x" * 32768)
        second = self.capture()
        second.holes["unrelated"] = {"tree:нет доступа": 1}
        self.assertEqual(compare(first, second), [(".", 8192, 40960, 32768)])
        self.assertEqual(compare(second, first), [(".", 40960, 8192, -32768)])
        self.assertEqual(sum(r[2] for r in compare(first, second, True)), 57344)

    def test_multiple_folder_runs_with_shared_group_in_middle(self):
        source = self.root / "shared"
        source.write_bytes(b"x" * 32768)
        os.link(source, self.root / "shared-alias")
        paths = []
        for i in range(5):
            folder = self.root / str(i)
            folder.mkdir()
            for j in range(3):
                path = folder / str(j)
                path.write_bytes(b"a" * (4096 * (i*3+j+1)))
                paths.append(path)
        old = self.capture()
        for i, path in enumerate(paths[::2]):
            os.link(path, self.root / f"link-{i}")
        new = self.capture()
        self.assertFalse(compare(old, new))
        self.assertFalse(compare(new, old))
        self.assertEqual(sum(row[1] for row in compare(old, new, True)), subtree_sizes(old)["."])
        self.assertEqual(sum(row[2] for row in compare(old, new, True)), subtree_sizes(new)["."])

    def test_new_and_disappearing_shared_file(self):
        empty = self.capture()
        file = self.root / "file"
        file.write_bytes(b"x" * 8192)
        os.link(file, self.root / "more")
        shared = self.capture()
        empty.holes["unrelated"] = {"tree:нет доступа": 1}
        self.assertEqual(compare(empty, shared), [(SHARED, 0, 8192, 8192)])
        self.assertEqual(compare(shared, empty), [(SHARED, 8192, 0, -8192)])

    @unittest.skipUnless(os.name == "nt", "Windows desktop")
    def test_history_screen_and_map_use_the_same_change(self):
        import tkinter as tk
        from watcher.desktop import Window

        source = self.root / "file"
        source.write_bytes(b"a" * MIB)
        self.capture()
        os.link(source, self.root / "alias")
        self.capture()
        window = tk.Tk()
        window.withdraw()
        ui = Window(window, self.db, self.root)
        try:
            ui.accept(ui.fetch_job.result(timeout=10))
            self.assertIn("В сопоставимых папках 0 Б", ui.detail.cget("text"))
            self.assertFalse(ui.movement)
            with source.open("ab") as stream:
                stream.write(b"a" * MIB)
            self.capture()
            ui.request()
            ui.accept(ui.fetch_job.result(timeout=10))
            self.assertIn("В сопоставимых папках +1.0 МиБ", ui.detail.cget("text"))
            ui.map_mode.set("Прирост")
            ui.map_page()
            self.assertEqual(ui.map_items, [(SHARED, MIB)])
            self.assertIsNone(ui.snapshot.single_index)
            self.assertFalse(ui.snapshot.hard_links)
        finally:
            ui.jobs.shutdown(wait=True)
            window.destroy()
