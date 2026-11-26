import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from watcher import storage
from watcher.history import PROJECT


class StorageTest(unittest.TestCase):
    def test_location_cancel_select_reopen_and_missing_drive(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as name:
            base = Path(name)
            settings = base / "preferences"
            with patch.object(storage, "settings_dir", return_value=settings), patch.object(storage, "packaged", return_value=True):
                with patch("watcher.storage_dialog.select_history", return_value=None):
                    self.assertIsNone(storage.open_history(None, interactive=True))
                self.assertFalse(settings.exists())
                alternate = base / "Журналы и история"
                alternate.mkdir()
                history = storage.chosen_history(alternate)
                self.assertEqual(history.directory, alternate / ".wastewatcher")
                self.assertEqual(storage.open_history(None, interactive=False).directory, history.directory)
                self.assertEqual(storage.chosen_history(history.directory).directory, history.directory)
                self.assertEqual(storage.open_history(base / "override", False).directory, base / "override")
                self.assertEqual(storage.remembered(), history.directory)
                alternate.rename(base / "offline")
                with self.assertRaises(ValueError):
                    storage.open_history(None, False)
                self.assertFalse(alternate.exists())

    def test_colliding_directory_is_preserved(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as name:
            base = Path(name)
            other = base / ".wastewatcher"
            other.mkdir()
            protected = other / "history.sqlite3"
            protected.write_bytes(b"existing file")
            with self.assertRaises(ValueError):
                storage.chosen_history(base)
            self.assertEqual(protected.read_bytes(), b"existing file")
