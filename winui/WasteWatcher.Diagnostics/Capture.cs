using System.Diagnostics;
using Microsoft.Diagnostics.Tracing.Session;

namespace WasteWatcher.Diagnostics;

internal static class Capture
{
    public static object Run(char drive, int seconds, CancellationToken stop, Action ready)
    {
        var volume = new Volume(drive);
        var events = new FileEvents(volume);
        var measurements = new Measurements();
        using var process = Process.GetCurrentProcess();
        string name = $"WasteWatcher.Disk.{Guid.NewGuid():N}";
        using var session = new TraceEventSession(name, TraceEventSessionOptions.Create |
            TraceEventSessionOptions.NoRestartOnCreate | TraceEventSessionOptions.NoPerProcessorBuffering)
        {
            StopOnDispose = true,
            BufferSizeMB = 8
        };

        events.Connect(session);
        var source = session.Source;
        var reader = Task.Factory.StartNew(() => source.Process(), TaskCreationOptions.LongRunning);
        long lost;
        var timer = Stopwatch.StartNew();
        TimeSpan cpu = process.TotalProcessorTime;
        long initial = volume.Free();
        measurements.Observe(0, initial, [], volume.Measure, Writer.Resolve);
        long lowest = initial;
        long high = initial;
        long free = initial;
        long biggestDrop = 0;
        int lowSecond = 0;
        int peakSecond = 0;
        int from = 0;
        int to = 0;
        Candidate[] candidates = [];
        long recovered = 0;
        DateTime startedUtc = DateTime.UtcNow;
        void SampleVolume()
        {
            int elapsed = (int)timer.Elapsed.TotalSeconds;
            free = volume.Free();
            measurements.Observe(elapsed, free, events.Drain(), volume.Measure, Writer.Resolve);
            if (free < lowest)
            {
                lowest = free;
                lowSecond = elapsed;
            }

            if (free >= high)
            {
                high = free;
                peakSecond = elapsed;
            }
            else if (elapsed - peakSecond > 300)
            {
                Sample maximum = measurements.History.Where(s => elapsed - s.Second <= 300)
                    .MaxBy(s => (s.Free, s.Second))!;
                high = maximum.Free;
                peakSecond = maximum.Second;
            }

            if (high - free > biggestDrop)
            {
                biggestDrop = high - free;
                from = peakSecond;
                to = elapsed;
                recovered = 0;
            }

            if (biggestDrop > 0 && elapsed - to <= 300)
            {
                long low = measurements.History.First(s => s.Second == to).Free;
                recovered = Math.Min(biggestDrop, Math.Max(recovered, free - low));
                if (elapsed - to <= 2)
                {
                    // Доставка ETW буферизуется. Учитываем ещё две секунды после минимума.
                    candidates = Rank(measurements.History, from);
                }
            }
        }

        try
        {
            ready();
            while (!stop.WaitHandle.WaitOne(1000))
            {
                if (reader.IsCompleted)
                {
                    reader.GetAwaiter().GetResult();
                    throw new InvalidOperationException();
                }

                SampleVolume();
                if (timer.Elapsed.TotalSeconds >= seconds)
                {
                    break;
                }
            }

            lost = session.EventsLost;
        }
        finally
        {
            session.Stop();
            reader.GetAwaiter().GetResult();
        }

        // Забираем последние события, доставленные при остановке провайдера.
        SampleVolume();
        var samples = measurements.History;
        var writers = samples.SelectMany(s => s.Processes).GroupBy(s => s.Process)
            .Select(g => new
            {
                g.Key.Pid,
                g.Key.Image,
                g.Key.Started,
                requestedBytes = g.Sum(row => row.Requested),
                peakObservedGrowth = g.Max(row => row.Growth),
                peakObservedShrink = g.Max(row => row.Shrink),
                observedDecrease = g.Sum(row => row.Reduced),
                noLongerVisible = g.Sum(row => row.Disappeared)
            })
            .OrderByDescending(row => row.peakObservedGrowth)
            .ThenByDescending(row => row.requestedBytes).Take(16).ToArray();

        process.Refresh();
        return new
        {
            version = 1,
            drive,
            startedUtc,
            elapsedSeconds = Math.Round(timer.Elapsed.TotalSeconds, 2),
            cancelled = stop.IsCancellationRequested,
            initialFree = initial,
            minimumFree = lowest,
            lowSecond,
            finalFree = free,
            biggestDrop,
            from,
            to,
            candidates,
            recovered,
            historyFrom = samples.First().Second,
            writers,
            events.PagingWrites,
            events.Events,
            events.Writes,
            events.Invalid,
            events.Unmapped,
            lost,
            skipped = events.Skipped + measurements.Skipped,
            measurements.Missed,
            measurements.Measured,
            measurements.Shared,
            volume.Failures,
            cpuPercent = Math.Round(100 * (process.TotalProcessorTime - cpu).TotalSeconds /
                (timer.Elapsed.TotalSeconds * Environment.ProcessorCount), 3),
            peakWorkingSet = process.PeakWorkingSet64
        };
    }
    internal sealed record Candidate(Writer Process, long Growth);

    internal static Candidate[] Rank(IEnumerable<Sample> samples, int from)
    {
        var window = samples.Where(sample => sample.Second >= from).ToArray();
        var baseline = window[0].Processes.ToDictionary(row => row.Process, row => row.Growth);
        return window.Skip(1).SelectMany(sample => sample.Processes).GroupBy(row => row.Process)
            .Select(g => new Candidate(g.Key, g.Max(row => row.Growth) - baseline.GetValueOrDefault(g.Key)))
            .Where(item => item.Growth > 0).OrderByDescending(item => item.Growth).Take(8).ToArray();
    }
}
