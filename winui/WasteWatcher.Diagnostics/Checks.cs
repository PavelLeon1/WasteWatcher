namespace WasteWatcher.Diagnostics;

internal static class Checks
{
    internal static int Run()
    {
        string exe = Environment.ProcessPath!;
        var volume = new Volume(exe[0]);
        if (volume.Accepts(volume.DevicePrefix + @"..\test") || volume.Accepts(@"\\server\test") ||
            volume.Accepts(volume.DevicePrefix + "test:stream") ||
            volume.Measure(volume.DevicePrefix + exe[3..]) is not { Bytes: > 0 })
        {
            throw new InvalidOperationException("Ошибка чтения метаданных или проверки тома");
        }

        Guid id = Guid.NewGuid();
        Writer Resolve(int pid) => new(pid, 10, "sample");
        var creation = new Activity("a", 12, 20, 200, true);
        var systemEnd = new Activity("a", 0, 25, 0, false, true);
        if (creation.Merge(systemEnd) != creation || systemEnd.Merge(creation) != creation ||
            creation.Merge(creation with
            {
                Pid = 13
            }).Pid != 0 ||
            creation.Merge(creation with
            {
                Pid = 0
            }).Pid != 0)
        {
            throw new InvalidOperationException("Ошибка объединения авторов записи");
        }

        var flush = new Measurements();
        void Observe(Activity activity, long size, int expected)
        {
            flush.Observe(flush.History.Count, 200000, new()
            {
                ["a"] = activity
            },
                _ => new Allocation(id, size), pid => pid == 0 ? Writer.Unknown : Resolve(pid));
            if (flush.History.Last().Processes.Single(row => row.Growth > 0).Process.Pid != expected)
            {
                throw new InvalidOperationException("Неверная атрибуция при изменении конца файла");
            }
        }

        Observe(creation, 200, 12);
        Observe(systemEnd, 200, 12);
        Observe(systemEnd, 100, 12);
        Observe(systemEnd, 300, 0);

        var tracker = new Measurements();
        void Test(int time, string key, long? size, int pid, bool created, long growth, long missing = 0)
        {
            tracker.Observe(time, 200000, new()
            {
                [key] = new(key, pid, 20, 200, created)
            },
                _ => size is long bytes ? new Allocation(id, bytes) : null, Resolve);
            var rows = tracker.History.Last().Processes;
            if (rows.Sum(row => row.Growth) != growth || rows.Sum(row => row.Disappeared) != missing)
            {
                throw new InvalidOperationException($"Некорректный баланс на шаге {time}");
            }
        }

        Test(0, "a", 900, 12, false, 0);
        Test(1, "a", 900, 12, false, 0);
        Test(2, "a", 1200, 12, false, 300);
        Test(3, "link", 1200, 12, false, 300);
        if (Capture.Rank(tracker.History, 0).Single().Growth != 300 || Capture.Rank(tracker.History, 2).Length != 0)
        {
            throw new InvalidOperationException("Вклад за период содержит более ранний рост");
        }

        Test(4, "link", 1300, 13, false, 400);
        if (!tracker.History.Last().Processes.Any(row => row.Process == Writer.Unknown && row.Growth == 400))
        {
            throw new InvalidOperationException("Общий файл приписан одному процессу");
        }

        Test(5, "a", null, 12, false, 0, 400);
        Test(6, "b", 700, 12, true, 700);
        Test(7, "b", 0, 12, false, 0);
        if (tracker.History.Last().Processes.Single().Reduced != 700)
        {
            throw new InvalidOperationException("Уменьшение размера не учтено");
        }

        tracker.Observe(1000, 0, [], _ => null, Resolve);
        if (tracker.History.Count != 1)
        {
            throw new InvalidOperationException("История не ограничена");
        }

        Console.WriteLine("OK");
        return 0;
    }
}
