"""WasteWatcher desktop and headless entry points."""
import argparse
import os
import sqlite3
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description="WasteWatcher — локальная история использования диска")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--scan", action="store_true", help="сохранить один снимок")
    action.add_argument("--watch", action="store_true", help="наблюдать до остановки из окна или Ctrl+C")
    action.add_argument("--stop", action="store_true", help="остановить фоновое наблюдение")
    parser.add_argument("path", nargs="?", help="локальная папка или диск (по умолчанию системный диск)")
    parser.add_argument("--verbose", action="store_true", help="записывать причины и пути пропусков в локальный журнал")
    parser.add_argument("--after-login", action="store_true", help="отложить первый фоновый обход на две минуты")
    parser.add_argument("--data-dir", metavar="PATH", help="точный путь к собственному каталогу данных WasteWatcher")
    parser.add_argument("--existing-history", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.existing_history and not args.watch:
        parser.error("--existing-history используется с --watch")
    if args.after_login and not args.watch:
        parser.error("--after-login используется с --watch")
    from watcher.history import Busy, setup_log
    from watcher.storage import history_location, open_history, open_location
    from watcher.monitor import run_watch
    from watcher.platform_io import checked_root, monitor_running, signal_monitor
    from watcher.views import size

    try:
        default = os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/"
        if args.watch:
            run_watch(args.path or default, args.data_dir, login=args.after_login, verbose=args.verbose,
                      require_existing=args.existing_history)
            return 0
        if args.stop:
            directory, _ = history_location(args.data_dir)
            if directory is None or signal_monitor(directory) or not directory.exists():
                return 0
            history = open_location(directory, existing=True)
        else:
            history = open_history(args.data_dir, not args.scan)
        if history is None:
            return 0
        role = "cli" if args.scan or args.stop else "desktop"
        setup_log(history.directory, role, args.verbose)
        if args.stop:
            history.stop_monitor()
            return 0
        target = args.path
        if not target and not args.scan:
            import time
            active = history.monitor_state()
            if (active and 0 <= time.time() - active[1] < 30 and os.path.isdir(active[0])
                    and (os.name != "nt" or monitor_running(history.directory))):
                target = active[0]
        root = checked_root(target or default)
        if args.scan:
            result = history.capture(root)
            used = sum(values[1] for values in result.folders.values())
            if sys.stdout:
                print(f"Снимок сохранён. Измерено {size(used)}. Мест с пропусками: {len(result.holes)}.")
        else:
            from watcher.desktop import launch
            launch(history, root, explicit_storage=args.data_dir is not None, verbose=args.verbose)
    except KeyboardInterrupt:
        return 130
    except (Busy, OSError, ValueError, sqlite3.Error) as exc:
        if sys.stderr:
            print(f"WasteWatcher: {exc}", file=sys.stderr)
        elif not (args.watch or args.scan or args.stop):
            from tkinter import messagebox
            messagebox.showerror("WasteWatcher", str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
