"""Сводка по уже измеренным данным. Имена в выводе задаёт приложение."""
from collections import Counter
from pathlib import Path, PureWindowsPath

from . import accounting, views
from .scanning import SHARED

# Закрытые файлы и резерв тома учитываются отдельно от дерева папок.
# Для них сравниваем только две явные, проверенные оценки одного типа.
EXTRAS = frozenset({
    "Резерв тома", "Файл подкачки", "Файл swapfile.sys", "Файл гибернации",
    "Журналы событий Windows", "Кэш Google Update", "Прочие закрытые файлы",
})
CACHE_NAMES = frozenset({"cache", "caches", ".cache", "gpucache", "code cache", "cache2"})


def category(prefix, key):
    """Каждая прямая дельта относится ровно к одной группе, включая отрицательные."""
    if key == SHARED:
        return "Общие файлы"
    path = prefix if key == "." else prefix + tuple(key.casefold().split("/"))
    if not path:
        return "Файлы в корне диска"
    if path[0] == "$recycle.bin":
        return "Корзина"
    if path[:3] == ("windows", "softwaredistribution", "download"):
        return "Загрузки обновлений Windows"
    if path[:4] == ("windows", "system32", "winevt", "logs"):
        return "Журналы событий Windows"
    if path[:2] == ("program files", "windowsapps"):
        return "Приложения WindowsApps"
    profile = path[0] == "users" and len(path) >= 3
    if profile:
        if path[2] in ("downloads", "загрузки"):
            return "Папка загрузок"
        if path[2] == "appdata" and len(path) > 4:
            local = path[4:] if path[3] == "local" else ()
            if local[:1] == ("temp",):
                return "Временные файлы"
            if local[:3] == ("google", "chrome", "user data") and not CACHE_NAMES.isdisjoint(local[3:]):
                return "Кэш Google Chrome"
            if local[:3] == ("microsoft", "edge", "user data") and not CACHE_NAMES.isdisjoint(local[3:]):
                return "Кэш Microsoft Edge"
            if local[:3] == ("mozilla", "firefox", "profiles") and "cache2" in local[3:]:
                return "Кэш Firefox"
    if path[:2] == ("windows", "temp") or path[0] in ("temp", "tmp"):
        return "Временные файлы"
    if path[0] == "windows":
        return "Папки Windows"
    if not CACHE_NAMES.isdisjoint(path[2:] if path[0] == "users" else path):
        return "Папки кэша"
    if (profile and path[2] == "appdata") or path[0] == "programdata":
        return "Данные приложений"
    if path[0] in ("program files", "program files (x86)"):
        return "Установленные программы"
    if profile:
        return "Файлы пользователей"
    return "Прочие папки"


class Breakdown:
    def __init__(self, root):
        path = PureWindowsPath(root)
        self.prefix = tuple(part.casefold() for part in path.parts[1:]) if path.anchor else ()
        target = Path(root)
        self.volume = bool(target.anchor and target == Path(target.anchor))
        self.groups = Counter()

    def add(self, key, delta):
        if delta:
            self.groups[category(self.prefix, key)] += delta

    def summary(self, before, after, change, measured_after):
        groups = self.groups.copy()
        capacity = None
        estimates = False
        if self.volume:
            measured_before = sum(row[1] for row in before.folders.values())
            old = views.volume_extras(before, measured_before)
            new = views.volume_extras(after, measured_after)
            unstable = views.balance_warning(before) or views.balance_warning(after)
            for label in EXTRAS.intersection(old, new):
                # Скачок внутри обхода не доказывает постоянное изменение между снимками.
                if unstable and label in accounting.SYSTEM_FILES.values():
                    continue
                delta = new[label] - old[label]
                if delta:
                    groups[label] += delta
                    estimates = True
            if (before.capacity is not None and after.capacity is not None
                    and 0 <= before.free <= before.capacity and 0 <= after.free <= after.capacity):
                capacity = after.capacity - before.capacity

        # Сокращения внутри категории компенсируют рост. Не делим валовой рост на потерю места.
        total = sum(groups.values())
        direction = change if self.volume else total
        order = sorted((name for name, value in groups.items() if value),
                       key=lambda name: (-groups[name] if direction >= 0 else groups[name], name))
        return dict(volume=self.volume, freeLoss=before.free-after.free, capacityDelta=capacity,
                    net=total, outside=change-total if self.volume else None, estimates=estimates,
                    partial=bool(before.holes or after.holes),
                    groups=[dict(name=name, bytes=groups[name]) for name in order])
