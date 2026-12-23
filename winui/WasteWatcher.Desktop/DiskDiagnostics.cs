using System.Diagnostics;
using System.Text;
using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    private Process? _diagnostics;
    private Loss? _openedLoss;

    private static string Describe(DiskReport report)
    {
        string when = Stamp(report.Start, "dd.MM.yyyy HH:mm:ss");
        if (report.Drop == 0)
        {
            return $"{when}  ·  Снижения свободного места не было.";
        }

        string end = Stamp(report.Low, "dd.MM HH:mm:ss");
        var text = new StringBuilder($"{when} — {end}\nНаибольшее снижение — {Size(report.Drop)}. ");
        text.Append($"Вернулось за время наблюдения — {Size(report.Recovered)}.");
        if (report.Lost > 0)
        {
            text.Append($"\nПотеряно событий ETW — {report.Lost}. Связь с программами ненадёжна.");
        }
        else if (report.Candidates.Length == 0)
        {
            text.Append("\nУстановить программу не удалось.");
        }
        else
        {
            text.Append("\nВозможные программы и наблюдаемый рост файлов");
            foreach (var candidate in report.Candidates)
            {
                text.Append($"\n{candidate.Name}  ·  +{Size(candidate.Growth)}");
            }

            text.Append("\nПики могли возникнуть в разное время. Складывать их нельзя.");
        }

        if (report.Skipped > 0 || report.Missed > 0)
        {
            text.Append($"\nЗа сеанс пропущено из-за лимитов — {report.Skipped}, недоступно при проверке — {report.Missed}.");
        }

        return text.ToString();
    }

    private void PresentDiagnostics(Dashboard data)
    {
        TracePanel.Visibility = data.IsVolume ? Visibility.Visible : Visibility.Collapsed;
        TraceHint.Text = data.CanTrace
            ? "Windows запросит разрешение. Сохраняются до 16 сводок с именами программ без путей к файлам."
            : "Для нового замера нужен исходный локальный том NTFS.";
        if (_diagnostics is null)
        {
            TraceButton.IsEnabled = TraceDuration.IsEnabled = data.CanTrace && data.Reports is not null;
            TraceStatus.Visibility = Visibility.Collapsed;
        }

        TraceRows.Children.Clear();
        TraceHistory.Visibility = data.Reports is { Length: > 0 } ? Visibility.Visible : Visibility.Collapsed;
        if (data.Reports is null)
        {
            TraceHint.Text = "Не удалось проверить сохранённые замеры. История снимков доступна.";
            return;
        }

        foreach (var report in data.Reports)
        {
            var label = Note(Describe(report));
            label.IsTextSelectionEnabled = true;
            AutomationProperties.SetAutomationId(label, $"TraceRow{TraceRows.Children.Count}");
            TraceRows.Children.Add(label);
        }
    }

    private static bool MatchesEvent(DiskReport report, Loss loss)
    {
        return report.Drop >= 512L * 1024 * 1024 && report.Low > loss.Start && report.Low <= loss.MinimumAt;
    }

    private void PresentRelatedTrace(Dashboard data, Loss loss)
    {
        _openedLoss = loss;
        // Привязываем только зафиксированный минимум на том же томе, внутри снижения.
        var related = data.Reports?.Where(r => MatchesEvent(r, loss)).ToArray();
        EventTrace.Visibility = related is { Length: > 0 } ? Visibility.Visible : Visibility.Collapsed;
        EventTrace.Text = related switch
        {
            [var report] => "В это время шёл замер. Совпадение по времени не доказывает причину.\n" + Describe(report),
            { Length: > 1 } => "С этим периодом совпали несколько замеров. Они доступны на странице «События».",
            _ => ""
        };
    }

    private void TraceMessage(string message)
    {
        TraceStatus.Text = message;
        TraceStatus.Visibility = Visibility.Visible;
    }

    private async void TraceClick(object sender, RoutedEventArgs args)
    {
        if (_diagnostics is not null)
        {
            TraceButton.IsEnabled = false;
            TraceMessage("Завершаем замер…");
            CloseInput(_diagnostics);
            return;
        }

        if (_data is not { CanTrace: true } data || _loading || data.Area.Length != 2 ||
            !char.IsAsciiLetter(data.Area[0]) || data.Area[1] != ':')
        {
            return;
        }

        int seconds = TraceDuration.SelectedIndex switch
        {
            0 => 60,
            2 => 900,
            _ => 300
        };
        string drive = data.Area[..1].ToUpperInvariant();
        TraceDuration.IsEnabled = TraceButton.IsEnabled = false;
        TraceMessage("Ожидаем разрешения Windows…");
        bool saving = false;
        try
        {
            string root = PythonBridge.ProjectRoot();
#if DEBUG
            const string config = "Debug";
#else
            const string config = "Release";
#endif
            string exe = Path.Combine(root, "winui", "WasteWatcher.Diagnostics", "bin", config,
                "net10.0-windows", "win-x64", "WasteWatcher.Diagnostics.exe");
            if (!File.Exists(exe))
            {
                throw new FileNotFoundException();
            }

            using var process = Process.Start(new ProcessStartInfo(exe)
            {
                WorkingDirectory = Path.GetDirectoryName(exe)!,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                ArgumentList = { "--drive", drive, "--seconds", seconds.ToString(), "--elevate", "--interactive" }
            }) ?? throw new InvalidOperationException();
            _diagnostics = process;
            using var limit = CancellationTokenSource.CreateLinkedTokenSource(_lifetime.Token);
            limit.CancelAfter(TimeSpan.FromSeconds(seconds + 120));
            using var close = limit.Token.Register(() => CloseInput(process));
            var errors = process.StandardError.ReadToEndAsync(limit.Token);
            string? first = await process.StandardOutput.ReadLineAsync(limit.Token);
            if (first is not """{"state":"ready"}""")
            {
                await process.WaitForExitAsync(limit.Token);
                TraceMessage(process.ExitCode == 3 ? "Разрешение не получено. Замер не начат." :
                    "Не удалось начать замер. Проверьте доступность локального диска NTFS.");
                return;
            }

            TraceButton.Content = "Завершить";
            TraceButton.IsEnabled = true;
            TraceMessage($"Наблюдаем за диском {drive} до {DateTime.Now.AddSeconds(seconds):HH:mm:ss}. " +
                "Можно завершить раньше. При закрытии окна результат не сохраняется.");
            string? line = await process.StandardOutput.ReadLineAsync(limit.Token);
            TraceButton.IsEnabled = false;
            await process.WaitForExitAsync(limit.Token);
            await errors;
            if (process.ExitCode != 0 || line is null || line.Length > 65536)
            {
                throw new InvalidDataException();
            }

            using var document = JsonDocument.Parse(line);
            var report = document.RootElement;
            if (report.GetProperty("drive").GetString() != drive)
            {
                throw new InvalidDataException();
            }

            saving = true;
            DiskReport[] reports = await PythonBridge.SaveAsync(data.Volume, report, _lifetime.Token);
            if (_data is Dashboard current && data.Area == current.Area && data.Volume == current.Volume)
            {
                _data = current with
                {
                    Reports = reports
                };
                PresentDiagnostics(_data);
                TraceHistory.IsExpanded = true;
                if (_inEvent && _openedLoss is not null)
                {
                    PresentRelatedTrace(_data, _openedLoss);
                }
            }

            TraceMessage($"Замер диска {drive} сохранён. Результат в последних замерах.");
        }
        catch (Exception error)
        {
            if (!_lifetime.IsCancellationRequested)
            {
                Debug.WriteLine($"Diagnostics failed: {error.GetType().Name}");
                TraceMessage(saving ? "Замер завершён, но сохранить сводку не удалось. Проверьте диск и каталог истории." :
                    error is FileNotFoundException ? "Сборщик не найден. Соберите решение целиком." :
                    "Замер прерван. Новая сводка не сохранена.");
            }
        }
        finally
        {
            _diagnostics = null;
            if (!_lifetime.IsCancellationRequested)
            {
                TraceButton.Content = "Начать замер";
                TraceDuration.IsEnabled = TraceButton.IsEnabled = _data is { CanTrace: true, Reports: not null };
            }
        }
    }

    private static void CloseInput(Process process)
    {
        try
        {
            process.StandardInput.Close();
        }
        catch (Exception error) when (error is IOException or InvalidOperationException)
        {
            // Сборщик уже завершился.
        }
    }
}
