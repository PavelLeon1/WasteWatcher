using Microsoft.Diagnostics.Tracing;
using Microsoft.Diagnostics.Tracing.Session;

namespace WasteWatcher.Diagnostics;

internal readonly record struct Activity(string Path, int Pid, long When, long Requested, bool Created,
    bool SystemEndOfFile = false)
{
    public Activity Merge(Activity next)
    {
        // Системное уведомление о конце файла само по себе не доказывает участие второго автора.
        if (SystemEndOfFile || next.SystemEndOfFile)
        {
            return SystemEndOfFile ? next : this;
        }

        return this with
        {
            Pid = Pid == next.Pid ? Pid : 0,
            When = Math.Min(When, next.When),
            Requested = Requested + next.Requested,
            Created = Created || next.Created
        };
    }
}

internal sealed class FileEvents(Volume volume)
{
    internal static readonly Guid Provider = new("edd08927-9cc4-4e65-b970-c2560fb5c289");

    private readonly Dictionary<ulong, string> _objects = [];
    private readonly Dictionary<ulong, string> _names = [];
    private readonly Lock _gate = new();
    private Dictionary<string, Activity> _pending = new(StringComparer.Ordinal);

    public long Events
    {
        get; private set;
    }
    public long Writes
    {
        get; private set;
    }
    public long Unmapped
    {
        get; private set;
    }
    public long Skipped
    {
        get; private set;
    }
    public long Invalid
    {
        get; private set;
    }

    public void Connect(TraceEventSession session)
    {
        session.Source.Dynamic.All += Receive;
        session.Source.UnhandledEvents += item =>
        {
            if (item.ProviderGuid == Provider)
            {
                Invalid++;
            }
        };
        // Не запрашиваем стеки, чтение содержимого и события перечисления каталогов.
        session.EnableProvider(Provider, TraceEventLevel.Verbose, 0x12B0,
            new TraceEventProviderOptions { EventIDsToEnable = [10, 11, 12, 14, 16, 17, 19, 30] });
    }

    public Dictionary<string, Activity> Drain()
    {
        lock (_gate)
        {
            var batch = _pending;
            _pending = new(StringComparer.Ordinal);
            return batch;
        }
    }

    private static ulong Number(TraceEvent item, string field)
    {
        return item.PayloadByName(field) switch
        {
            ulong value => value,
            long value => unchecked((ulong)value),
            uint value => value,
            int value => unchecked((uint)value),
            ushort value => value,
            _ => 0
        };
    }

    public long PagingWrites
    {
        get; private set;
    }

    private void Receive(TraceEvent item)
    {
        if (item.ProviderGuid != Provider)
        {
            return;
        }

        Events++;
        try
        {
            int id = (int)item.ID;
            bool nameEvent = id is 10 or 11;
            ulong key = Number(item, nameEvent ? "FileKey" : "FileObject");
            var table = nameEvent ? _names : _objects;
            if (id is 11 or 14 or 19)
            {
                table.Remove(key);
                if (id == 19)
                {
                    _names.Remove(Number(item, "FileKey"));
                }

                return;
            }

            string? path;
            if (id is 10 or 12 or 30)
            {
                table.Remove(key);
                path = item.PayloadByName("FileName") as string;
                if (key == 0 || path is null)
                {
                    Invalid++;
                    return;
                }

                if (!volume.Accepts(path))
                {
                    return;
                }

                if (table.Count < 4096)
                {
                    table[key] = path;
                }
                else
                {
                    Skipped++;
                }

                if (id != 30)
                {
                    return;
                }
            }
            else
            {
                if (id is not (16 or 17) || (id == 17 && Number(item, "InfoClass") is not (19 or 20)))
                {
                    return;
                }

                if (!_objects.TryGetValue(key, out path) && !_names.TryGetValue(Number(item, "FileKey"), out path))
                {
                    Unmapped++;
                    return;
                }
            }

            if (item.ProcessID == Environment.ProcessId)
            {
                return;
            }

            // При несовпадении потоков не приписываем отложенную запись процессу из заголовка.
            ulong issuer = Number(item, item.Version == 0 ? "ThreadId" : "IssuingThreadId");
            int pid = item.ProcessID > 4 && issuer == (uint)item.ThreadID ? item.ProcessID : 0;
            long bytes = id == 16 ? (uint)Number(item, "IOSize") : 0;
            ulong flags = id == 16 ? Number(item, "IOFlags") : 0;
            // Повторная запись страниц кеша не является новым запросом приложения.
            if ((flags & 0x2) != 0)
            {
                PagingWrites++;
                return;
            }

            if (id == 16)
            {
                Writes++;
            }

            bool systemEnd = id == 17 && item.ProcessID <= 4 && Number(item, "InfoClass") == 20;
            var change = new Activity(path, pid, item.TimeStamp.ToUniversalTime().Ticks, bytes, id == 30, systemEnd);
            lock (_gate)
            {
                if (_pending.TryGetValue(path, out Activity previous))
                {
                    _pending[path] = previous.Merge(change);
                }
                else if (_pending.Count < 1024)
                {
                    _pending.Add(path, change);
                }
                else
                {
                    Skipped++;
                }
            }
        }
        catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or IndexOutOfRangeException or OverflowException)
        {
            Invalid++;
        }
    }
}
