using System.Diagnostics;
using System.Text;
using System.Text.Json;

namespace WasteWatcher.Desktop;

internal sealed class ExpiredSelectionException : Exception
{
}

internal static class PythonBridge
{
    private static readonly JsonSerializerOptions _json = new(JsonSerializerDefaults.Web);

    public static string ProjectRoot()
    {
        // Для разработки используем только интерпретатор из этого проекта.
        DirectoryInfo? project = new(AppContext.BaseDirectory);
        while (project is not null && !File.Exists(Path.Combine(project.FullName, "WasteWatcher.Desktop.csproj")))
        {
            project = project.Parent;
        }

        return project?.Parent?.Parent?.FullName ?? throw new DirectoryNotFoundException();
    }

    public static async Task<Dashboard?> ReadAsync(string? snapshot, string? compare, CancellationToken cancellation,
        string? drive = null)
    {
        return (await RequestAsync(snapshot, compare, null, cancellation, drive: drive)).Data;
    }

    public static async Task<DiskReport[]> SaveAsync(string volume, JsonElement report, CancellationToken cancellation)
    {
        string payload = JsonSerializer.Serialize(new
        {
            volume,
            report
        });
        var result = await RequestAsync(null, null, payload, cancellation);
        return result.Reports ?? throw new InvalidDataException();
    }

    public static async Task<ObserverInfo> ObserverAsync(string action, string? target, object? value,
        CancellationToken cancellation)
    {
        string payload = JsonSerializer.Serialize(new
        {
            action,
            target,
            value
        }) + "\n";
        var result = await RequestAsync(null, null, payload, cancellation, action);
        return result.Observer ?? throw new InvalidDataException();
    }

    public static Task<BridgeResponse> SetPinAsync(SnapshotChoice snapshot, string volume, string? drive,
        CancellationToken cancellation)
    {
        return RequestAsync(snapshot.Key, null, null, cancellation, drive: drive,
            pin: !snapshot.Pinned, volume: volume);
    }

    private static async Task<BridgeResponse> RequestAsync(string? snapshot, string? compare,
        string? payload, CancellationToken cancellation, string? action = null, string? drive = null,
        bool? pin = null, string? volume = null)
    {
        string root = ProjectRoot();
        string python = Path.Combine(root, ".venv", "Scripts", "python.exe");
        if (!File.Exists(python) || !File.Exists(Path.Combine(root, "watcher", "winui_bridge.py")))
        {
            throw new FileNotFoundException();
        }

        ProcessStartInfo start = new(python)
        {
            WorkingDirectory = root,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = payload is not null,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            ArgumentList = { "-E", "-s", "-X", "utf8", "-m", "watcher.winui_bridge" }
        };

        if (payload is not null)
        {
            start.ArgumentList.Add(action is null ? "--save-diagnostic" : "--observer");
        }

        if (pin.HasValue)
        {
            start.ArgumentList.Add("--pin");
            start.ArgumentList.Add(pin.Value ? "on" : "off");
            start.ArgumentList.Add("--volume");
            start.ArgumentList.Add(volume ?? throw new InvalidDataException());
        }

        if (drive is not null)
        {
            start.ArgumentList.Add("--drive");
            start.ArgumentList.Add(drive);
        }

        if (snapshot is not null)
        {
            start.ArgumentList.Add("--snapshot");
            start.ArgumentList.Add(snapshot);
        }

        if (compare is not null)
        {
            start.ArgumentList.Add("--compare");
            start.ArgumentList.Add(compare);
        }

        string[] args = Environment.GetCommandLineArgs();
        if (args is [_, "--directory", ..])
        {
            if (args.Length != 3 || !Path.IsPathFullyQualified(args[2]))
            {
                throw new InvalidDataException();
            }

            start.ArgumentList.Add("--directory");
            start.ArgumentList.Add(args[2]);
        }

        using Process process = Process.Start(start) ?? throw new InvalidOperationException();
        using var limit = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        bool capture = action == "capture";
        if (!capture)
        {
            limit.CancelAfter(TimeSpan.FromSeconds(45));
        }
        try
        {
            Task<string> output = process.StandardOutput.ReadToEndAsync(limit.Token);
            Task<string> errors = process.StandardError.ReadToEndAsync(limit.Token);
            if (payload is not null)
            {
                await process.StandardInput.BaseStream.WriteAsync(Encoding.UTF8.GetBytes(payload), limit.Token);
                if (!capture)
                {
                    process.StandardInput.Close();
                }
            }

            await process.WaitForExitAsync(limit.Token).ConfigureAwait(false);
            await Task.WhenAll(output, errors).ConfigureAwait(false);
            // Сохраняем только сводные показатели, без путей и текста исключений.
            string metric = errors.Result.Trim();
            if (metric.StartsWith("read_ms=", StringComparison.Ordinal) && int.TryParse(metric[8..], out int elapsed))
            {
                Debug.WriteLine($"Python read: {elapsed} ms");
            }

            if (process.ExitCode == 3 && metric == "history_error=ExpiredSelection")
            {
                throw new ExpiredSelectionException();
            }

            if (process.ExitCode == 5)
            {
                throw new ObserverBusyException();
            }

            if (process.ExitCode == 6)
            {
                throw new LowMemoryException();
            }

            if (process.ExitCode != 0)
            {
                throw new InvalidDataException();
            }

            var response = JsonSerializer.Deserialize<BridgeResponse>(await output, _json);
            if (response is not { Version: 1 })
            {
                throw new InvalidDataException();
            }

            return response;
        }
        catch (OperationCanceledException)
        {
            if (capture)
            {
                // Закрытие канала отменяет сканирование, сохраняя атомарность записи SQLite.
                process.StandardInput.Close();
                await process.WaitForExitAsync().ConfigureAwait(false);
            }
            else if (!process.HasExited)
            {
                process.Kill();
            }

            throw;
        }
    }
}

internal sealed class ObserverBusyException : Exception
{
}

internal sealed class LowMemoryException : Exception
{
}
