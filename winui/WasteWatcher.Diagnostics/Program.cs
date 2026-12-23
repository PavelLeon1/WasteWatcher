using System.ComponentModel;
using System.Diagnostics;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using Microsoft.Win32.SafeHandles;

namespace WasteWatcher.Diagnostics;

internal static class Program
{
    [DllImport("kernel32.dll")]
    private static extern bool GetNamedPipeClientProcessId(SafePipeHandle pipe, out uint pid);

    [DllImport("kernel32.dll")]
    private static extern bool GetNamedPipeServerProcessId(SafePipeHandle pipe, out uint pid);

    private static readonly JsonSerializerOptions _json = new(JsonSerializerDefaults.Web);

    private static async Task<int> Main(string[] args)
    {
        Console.OutputEncoding = Encoding.UTF8;
        if (args is ["--self-test"])
        {
            return Checks.Run();
        }

        bool interactive = args is [_, _, _, _, "--elevate", "--interactive"] && Console.IsInputRedirected;
        if (interactive)
        {
            args = args[..5];
        }

        if (args is not ["--drive", var letter, "--seconds", var duration, ..] ||
            letter.Length != 1 || !char.IsAsciiLetter(letter[0]) ||
            !int.TryParse(duration, out int seconds) || seconds is < 10 or > 14400 ||
            !(args.Length == 4 || args is [_, _, _, _, "--elevate"] ||
              (args is [_, _, _, _, "--worker", var token] && Guid.TryParseExact(token, "N", out _))))
        {
            Console.Error.WriteLine("WasteWatcher.Diagnostics.exe --drive C --seconds 900 [--elevate] | --self-test");
            return 2;
        }

        char drive = char.ToUpperInvariant(letter[0]);
        using var stop = new CancellationTokenSource();
        if (interactive)
        {
            // Канал принадлежит обычному процессу WinUI. При закрытии окна или
            // нажатии «Завершить» прекращаем сбор и возвращаем готовую часть отчёта.
            _ = Task.Run(() =>
            {
                try
                {
                    Console.OpenStandardInput().ReadByte();
                }
                catch (IOException)
                {
                    // Дескриптор уже закрыт.
                }

                try
                {
                    stop.Cancel();
                }
                catch (ObjectDisposedException)
                {
                    // Сеанс завершился по времени.
                }
            });
        }

        Console.CancelKeyPress += (_, e) =>
        {
            e.Cancel = true;
            stop.Cancel();
        };

        try
        {
            bool admin = new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator);
            if (args.Length == 5 && !admin)
            {
                return await ElevateAsync(drive, seconds, stop.Token);
            }

            if (args.Length == 6)
            {
                if (!admin)
                {
                    return 3;
                }

                return await CollectAsync(drive, seconds, args[5], stop);
            }

            return Run(drive, seconds, stop.Token, Console.Out);
        }
        catch (Win32Exception error) when (error.NativeErrorCode == 1223)
        {
            Console.Error.WriteLine("Запуск отменён в окне UAC.");
            return 3;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine($"Ошибка запуска {error.GetType().Name} 0x{error.HResult:X8}");
            return 4;
        }
    }

    private static int Run(char drive, int seconds, CancellationToken stop, TextWriter output)
    {
        try
        {
            var report = Capture.Run(drive, seconds, stop, () => output.WriteLine("""{"state":"ready"}"""));
            output.WriteLine(JsonSerializer.Serialize(report, _json));
            return 0;
        }
        catch (Exception error)
        {
            bool denied = error is UnauthorizedAccessException || error.HResult == unchecked((int)0x80070005);
            output.WriteLine(JsonSerializer.Serialize(new
            {
                error = error.GetType().Name,
                code = error.HResult,
                reason = denied ? "access_denied" : "trace_failed"
            }));
            return denied ? 3 : 4;
        }
    }

    // Дочерний процесс принимает только букву, длительность и одноразовый идентификатор.
    // При закрытии канала прекращаем наблюдение. Команд или путей из канала нет.
    private static async Task<int> CollectAsync(char drive, int seconds, string token, CancellationTokenSource stop)
    {
        using var pipe = new NamedPipeClientStream(".", "WasteWatcher.Disk." + token, PipeDirection.InOut,
            PipeOptions.Asynchronous, TokenImpersonationLevel.Anonymous);
        await pipe.ConnectAsync(5000, stop.Token);
        if (!GetNamedPipeServerProcessId(pipe.SafePipeHandle, out uint pid))
        {
            return 3;
        }

        using var parent = Process.GetProcessById(checked((int)pid));
        if (!string.Equals(parent.MainModule?.FileName, Environment.ProcessPath, StringComparison.OrdinalIgnoreCase))
        {
            return 3;
        }

        using var output = new StreamWriter(pipe, new UTF8Encoding(false)) { AutoFlush = true };
        _ = StopOnDisconnectAsync(pipe, stop);
        return Run(drive, seconds, stop.Token, output);
    }

    private static async Task StopOnDisconnectAsync(PipeStream pipe, CancellationTokenSource stop)
    {
        try
        {
            await pipe.ReadExactlyAsync(new byte[1]);
        }
        catch (IOException)
        {
            // Канал закрыт досрочно.
        }
        catch (ObjectDisposedException)
        {
            return;
        }

        try
        {
            await stop.CancelAsync();
        }
        catch (ObjectDisposedException)
        {
            // Штатное завершение процесса.
        }
    }

    private static async Task<int> ElevateAsync(char drive, int seconds, CancellationToken stop)
    {
        string token = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream("WasteWatcher.Disk." + token, PipeDirection.InOut, 1,
            PipeTransmissionMode.Byte, PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
        var start = new ProcessStartInfo(Environment.ProcessPath!)
        {
            UseShellExecute = true,
            Verb = "runas",
            WorkingDirectory = Environment.SystemDirectory,
            WindowStyle = ProcessWindowStyle.Hidden,
            Arguments = $"--drive {drive} --seconds {seconds} --worker {token}"
        };
        using var child = Process.Start(start) ?? throw new InvalidOperationException();
        using var limit = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        await server.WaitForConnectionAsync(limit.Token);
        if (!GetNamedPipeClientProcessId(server.SafePipeHandle, out uint pid) || pid != child.Id)
        {
            return 3;
        }

        limit.CancelAfter(TimeSpan.FromSeconds(seconds + 30));
        using var registration = stop.Register(() =>
        {
            try
            {
                server.WriteByte(0);
            }
            catch (Exception ex) when (ex is IOException or InvalidOperationException)
            {
                // Процесс уже завершился.
            }
        });

        using var input = new StreamReader(server, Encoding.UTF8);
        for (int i = 0; i < 2; i++)
        {
            string? line = await input.ReadLineAsync(limit.Token);
            if (line is null)
            {
                break;
            }

            Console.WriteLine(line);
        }

        await child.WaitForExitAsync(limit.Token);
        return child.ExitCode;
    }
}
