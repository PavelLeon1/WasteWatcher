"""Select the persistent history directory independently of the executable."""
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from .history import DATA, PROJECT, History, prepare, safe_file
from .platform_io import checked_root
from .recovery import StorageOffline


def packaged():
    return bool(getattr(sys, "frozen", False))


def settings_dir():
    if packaged():
        return Path(os.environ["LOCALAPPDATA"]) / "WasteWatcher.Settings"
    return PROJECT / ".wastewatcher-settings"


def remembered():
    folder = settings_dir()
    if not folder.exists():
        return None
    prepare(folder)
    path = folder / "location.json"
    safe_file(path)
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    location = value.get("directory") if isinstance(value, dict) else None
    if not isinstance(location, str) or not Path(location).is_absolute():
        raise ValueError("Не удалось прочитать расположение истории.")
    return Path(location)


def remember(directory):
    folder = settings_dir()
    prepare(folder)
    destination = folder / "location.json"
    safe_file(destination)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as temp:
        json.dump({"directory": str(directory)}, temp, ensure_ascii=False)
    try:
        os.replace(temp.name, destination)
    except OSError:
        Path(temp.name).unlink(missing_ok=True)
        raise


def storage_path(parent):
    return parent if parent.name.lower() == ".wastewatcher" else parent / ".wastewatcher"


def chosen_history(parent):
    parent = checked_root(parent)
    if parent.is_relative_to(settings_dir()) or (packaged() and hasattr(sys, "_MEIPASS") and parent.is_relative_to(Path(sys._MEIPASS))):
        raise ValueError("Выберите постоянную папку вне служебного каталога программы.")
    directory = storage_path(parent)
    history = History(directory)
    remember(directory)
    return history


def history_location(override):
    """Resolve the destination once, including while its drive is offline."""
    if override is not None:
        return Path(override).absolute(), False
    directory = remembered()
    if directory is not None:
        return directory, True
    if not packaged():
        return DATA, False
    return None, False


def open_location(directory, existing, *, timeout=10):
    try:
        return History(directory, timeout=timeout, existing=existing)
    except FileNotFoundError as exc:
        if existing:
            raise StorageOffline("Сохранённая папка недоступна. Подключите диск или выберите другую папку.") from exc
        raise


def open_history(override, interactive):
    try:
        directory, existing = history_location(override)
        if directory is not None:
            return open_location(directory, existing)
    except (OSError, ValueError) as exc:
        if not interactive or override is not None:
            raise
        from .storage_dialog import select_history
        return select_history(problem=str(exc))
    if not interactive:
        raise ValueError("Откройте WasteWatcher и выберите папку истории или укажите --data-dir.")
    from .storage_dialog import select_history
    return select_history()
