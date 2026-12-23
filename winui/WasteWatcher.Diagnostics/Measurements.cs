using System.Diagnostics;

namespace WasteWatcher.Diagnostics;

internal readonly record struct Writer(int Pid, long Started, string Image)
{
    public static Writer Unknown => new(0, 0, "не определён");

    public static Writer Resolve(int pid)
    {
        if (pid > 4)
        {
            try
            {
                using var process = Process.GetProcessById(pid);
                long started = process.StartTime.ToUniversalTime().Ticks;
                string image = Path.GetFileName(process.ProcessName);
                if (image.Length is > 0 and <= 128 && !image.Any(char.IsControl))
                {
                    return new(pid, started, image);
                }
            }
            catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception)
            {
                // Процесс успел завершиться или недоступен. Не запрашиваем дополнительные права.
            }
        }

        return Unknown;
    }
}

internal sealed record Observation(Writer Process, long Requested, long Growth, long Shrink, long Disappeared, long Reduced);
internal sealed record Sample(int Second, long Free, Observation[] Processes);

internal sealed class Measurements
{
    private sealed class Tracked(Writer writer, string path, long initial, long size, int second)
    {
        public Writer Owner = writer;
        public string Path = path;
        public long Initial = initial;
        public long Size = size;
        public int Last = second;
    }

    private sealed class Totals
    {
        public long Requested;
        public long Growth;
        public long Shrink;
        public long Disappeared;
        public long Reduced;
    }

    private readonly Dictionary<Guid, Tracked> _files = [];
    private readonly Queue<Sample> _history = new();

    public long Missed
    {
        get; private set;
    }
    public long Skipped
    {
        get; private set;
    }
    public long Measured
    {
        get; private set;
    }
    public long Shared
    {
        get; private set;
    }
    public IReadOnlyCollection<Sample> History => _history;

    public void Observe(int second, long free, Dictionary<string, Activity> batch,
        Func<string, Allocation?> measure, Func<int, Writer> resolve)
    {
        var owners = new Dictionary<int, Writer>();
        var totals = new Dictionary<Writer, Totals>();
        Totals For(Writer owner)
        {
            if (!totals.TryGetValue(owner, out Totals? sum))
            {
                sum = new Totals();
                totals.Add(owner, sum);
            }

            return sum;
        }

        var seen = new HashSet<Guid>();
        int budget = 128;
        foreach (Activity activity in batch.Values.OrderByDescending(row => row.Requested))
        {
            if (budget <= 0)
            {
                Skipped++;
                continue;
            }

            budget--;
            if (!owners.TryGetValue(activity.Pid, out Writer writer))
            {
                writer = resolve(activity.Pid);
                owners[activity.Pid] = writer;
            }

            if (writer.Started > activity.When)
            {
                writer = Writer.Unknown;
            }

            For(writer).Requested += activity.Requested;
            Allocation? result = measure(activity.Path);
            if (result is not Allocation state)
            {
                Missed++;
                continue;
            }

            Measured++;
            seen.Add(state.Id);
            if (!_files.TryGetValue(state.Id, out Tracked? file))
            {
                if (_files.Count >= 512)
                {
                    Skipped++;
                    continue;
                }

                // Для существующего файла первый замер задаёт базу. Запрошенные
                // байты не участвуют в расчёте места, включая перезапись на месте.
                long baseline = activity.Created ? 0 : state.Bytes;
                file = new Tracked(writer, activity.Path, baseline, state.Bytes, second);
                _files.Add(state.Id, file);
            }
            else
            {
                // После сброса кеша система может ещё раз сообщить тот же размер.
                // Самостоятельный рост без известного автора оставляем неопределённым.
                if (writer != file.Owner && (!activity.SystemEndOfFile || state.Bytes > file.Size))
                {
                    Shared++;
                    file.Owner = Writer.Unknown;
                }

                file.Path = activity.Path;
                file.Last = second;
                For(file.Owner).Reduced += Math.Max(0, file.Size - state.Bytes);
                file.Size = state.Bytes;
            }
        }

        foreach ((Guid id, Tracked file) in _files)
        {
            if (second - file.Last > 900 || (file.Size == file.Initial && second - file.Last > 60))
            {
                _files.Remove(id);
                continue;
            }

            // Приоритет у новых событий. Повторно проверяем растущие файлы,
            // чтобы заметить удаление даже при пропуске события закрытия.
            bool due = second - file.Last <= 20 || (second + (id.GetHashCode() & 15)) % 15 == 0;
            if (!seen.Contains(id) && file.Size > file.Initial && budget > 0 && due)
            {
                budget--;
                if (measure(file.Path) is not Allocation state || state.Id != id)
                {
                    For(file.Owner).Disappeared += file.Size - file.Initial;
                    _files.Remove(id);
                    continue;
                }

                For(file.Owner).Reduced += Math.Max(0, file.Size - state.Bytes);
                file.Size = state.Bytes;
            }

            Totals total = For(file.Owner);
            total.Growth += Math.Max(0, file.Size - file.Initial);
            total.Shrink += Math.Max(0, file.Initial - file.Size);
        }

        var rows = totals.Select(entry => new Observation(entry.Key, entry.Value.Requested, entry.Value.Growth,
            entry.Value.Shrink, entry.Value.Disappeared, entry.Value.Reduced))
            .OrderByDescending(row => Math.Max(row.Requested, row.Growth + row.Disappeared + row.Shrink + row.Reduced))
            .Take(16).ToArray();
        Skipped += Math.Max(0, totals.Count - rows.Length);
        _history.Enqueue(new Sample(second, free, rows));
        while (_history.Peek().Second < second - 900 || _history.Count > 902)
        {
            _history.Dequeue();
        }
    }
}
