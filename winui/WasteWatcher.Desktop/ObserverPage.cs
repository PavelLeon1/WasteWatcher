using System.Diagnostics;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Windows.Storage.Pickers;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    private static readonly string[] _profiles = ["compact", "balanced", "detailed"];
    private static readonly string[] _speeds = ["auto", "adaptive", "quiet"];
    private static readonly int[] _rates = [1800, 3600, 7200, 14400];
    private readonly DispatcherTimer _pollTimer = new();
    private ObserverInfo? _observer;
    private CancellationTokenSource? _capture;
    private string[] _areas = [];
    private bool _syncOptions;
    private bool _reading;
    private bool _changing;
    private bool _expanded;
    private bool _choosing;
    private bool _alertActive;
    private int _revision;

    private bool IsControlPage => ReferenceEquals(Navigation.SelectedItem, ObserverTab)
        || ReferenceEquals(Navigation.SelectedItem, SettingsTab);

    private void StartObserverUpdates()
    {
        ThemeChoice.SelectedIndex = (int)Shell.RequestedTheme;
        SetControls();
        _pollTimer.Interval = TimeSpan.FromSeconds(60);
        _pollTimer.Tick += async (_, _) =>
        {
            await ReadObserverAsync();
        };
        _pollTimer.Start();
        _ = ReadObserverAsync();
    }

    private void ResizeObserver(double width)
    {
        StackColumns(WatchStats, width < 558);
        StackColumns(ScanColumns, width < 558);
        foreach (Grid row in new[] { WatchRow, StartupRow, AreaRow, RateRow, SpeedRow, PlanRow, AlertsRow, ThemeRow })
        {
            bool stack = width < (row == WatchRow ? 650 : 565);
            var input = (FrameworkElement)row.Children[1];
            Grid.SetRow(input, stack ? 1 : 0);
            Grid.SetColumn(input, stack ? 0 : 1);
            row.RowSpacing = stack ? 10 : 0;
            row.ColumnSpacing = stack ? 0 : 14;
            input.HorizontalAlignment = stack ? HorizontalAlignment.Left : HorizontalAlignment.Right;
        }
    }

    private void ShowScanStats(RecentSnapshot? last)
    {
        if (last?.Stats is not ScanStats stats)
        {
            ScanCard.Visibility = Visibility.Collapsed;
            return;
        }

        ScanCard.Visibility = Visibility.Visible;
        ScanHeading.Text = $"{stats.Kind} обход  ·  Снимок № {last.Number}";
        ScanDuration.Text = ScanTime(stats.ElapsedMs);
        ScanCpu.Text = ScanTime(stats.CpuMs);
        ScanMemory.Text = stats.CacheBytes == 0 ? "Не использован" : Size(stats.CacheBytes);
        ScanSavings.Text = SavedReads(stats);
        ScanReference.Text = stats.Baseline is ScanBaseline prior
            ? $"Относительно полного обхода № {prior.Number}  ·  Время {ScanDifference(stats.ElapsedMs, prior.ElapsedMs)}  ·  Время процессора {ScanDifference(stats.CpuMs, prior.CpuMs)}"
            : stats.ReusedDirs > 0 ? "В истории нет полного обхода в том же режиме."
            : stats.CacheBytes > 0 ? "Кэш подготовлен для следующих обходов." : "Обход выполнен без кэша.";
        ShowResources(stats.Resources);
    }

    private void ShowResources(ScanResources? resources)
    {
        ResourceDetails.Visibility = resources is null ? Visibility.Collapsed : Visibility.Visible;
        if (resources is null)
        {
            return;
        }

        AvailableMemory.Text = resources.AvailableMiB is int memory
            ? $"Минимум доступной ОЗУ  ·  {Size(memory * 1048576L)}"
            : "Данные об оперативной памяти недоступны";
        if (resources.MemoryLimited > 0)
        {
            AvailableMemory.Text += "  ·  Обход замедлен из-за нехватки памяти";
        }

        if (resources.MinFrequency is not int low || resources.MaxFrequency is not int high)
        {
            ProcessorFrequency.Text = "Нет замеров частоты процессора";
            return;
        }

        string range = low == high ? $"{low}" : $"{low}–{high}";
        ProcessorFrequency.Text = $"Частота процессора  ·  {range}% от максимальной";
        if (resources.BusyFrequency is int busy)
        {
            ProcessorFrequency.Text += $"  ·  При загрузке от 70% минимум {busy}%";
        }

        if (resources.LowBusyStreak >= 3)
        {
            ProcessorFrequency.Text += "\nЧастота оставалась низкой под нагрузкой. Причина неизвестна.";
        }
    }

    private async void RefreshObserver(object sender, RoutedEventArgs args)
    {
        await ReadObserverAsync();
    }

    private async Task ReadObserverAsync()
    {
        if (_reading || _changing || _choosing || _lifetime.IsCancellationRequested)
        {
            return;
        }

        int revision = _revision;
        _reading = true;
        try
        {
            var result = await PythonBridge.ObserverAsync("status", null, null, _lifetime.Token);
            if (!_lifetime.IsCancellationRequested && revision == _revision && !_changing && !_choosing)
            {
                if (_observer is null)
                {
                    Message("");
                }

                PresentObserver(result);
                if (_awaitingFirst && !IsControlPage && result.Drives.Any(d =>
                    d.Target == (_historyDrive ?? result.Target) && d.Recent.Length > 0))
                {
                    await LoadAsync(null);
                }
            }
        }
        catch (Exception error) when (!_lifetime.IsCancellationRequested && revision == _revision)
        {
            Debug.WriteLine($"Observer read failed: {error.GetType().Name}");
            _observer = null;
            WatchTitle.Text = ObserverState.Text = "Нет данных о состоянии";
            WatchHint.Text = "";
            UpdateObserver(false);
            Message("Не удалось открыть хранилище. Проверьте подключение диска и обновите состояние.");
        }
        catch (Exception) when (_lifetime.IsCancellationRequested || revision != _revision)
        {
        }
        finally
        {
            _reading = false;
            if (!_lifetime.IsCancellationRequested)
            {
                SetControls();
            }
        }
    }

    private void Message(string text)
    {
        ObserverMessage.Text = text;
        ObserverMessage.Visibility = IsControlPage && text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private void SetControls()
    {
        bool ready = _observer is not null && !_changing && !_choosing;
        WatchToggle.IsEnabled = ready && _observer is { Legacy: false } info && (info.Available || info.Running);
        StopButton.IsEnabled = ready && _observer?.Running == true;
        ObserverRefresh.IsEnabled = !_changing;
        AreaChoice.IsEnabled = ready && _observer?.Drives.Length == 1;
        AlertsSwitch.IsEnabled = ready;
        foreach (var toggle in _driveSwitches)
        {
            toggle.IsEnabled = ready && _observer?.Legacy == false;
        }
        RateChoice.IsEnabled = PlanChoice.IsEnabled = SpeedChoice.IsEnabled = ready && _observer?.Legacy == false;
        StartupSwitch.IsEnabled = ready && _observer is { Startup: "on" or "installed" } or { Startup: "off", Available: true };
        CaptureButton.IsEnabled = _capture is not null || ready && _observer is ObserverInfo state
            && state.Drives.Any(d => d.Available) && !state.Drives.Any(d => d.Note == "сканирование");
        CaptureText.Text = _capture is null ? "Создать снимок" : "Отменить обход";
        CaptureProgress.Visibility = _capture is null ? Visibility.Collapsed : Visibility.Visible;
    }

    private static string ScopeName(string path)
    {
        return Path.GetPathRoot(path) == path ? $"Диск {path[..2].ToUpperInvariant()}" : path;
    }

    private void PresentObserver(ObserverInfo info)
    {
        _observer = info;
        string title = !info.Running ? "Наблюдение остановлено" : !info.Fresh ? "Нет свежего отклика"
            : info.Paused ? "Наблюдение на паузе" : "Наблюдение активно";
        ObserverState.Text = title;
        UpdateObserver(info.Fresh && !info.Paused);
        WatchTitle.Text = _capture is null ? title : "Создаём снимок…";
        WatchHint.Text = (info.Drives.Length > 1 ? $"Основная область · {ScopeName(info.Target)}" : ScopeName(info.Target))
            + (info.Beat is double beat ? $"  ·  Отклик в {Stamp(beat, "HH:mm:ss")}" : "");
        WatchToggle.Content = !info.Running ? "Запустить" : info.Paused ? "Продолжить" : "Пауза";
        StopButton.Visibility = info.Running ? Visibility.Visible : Visibility.Collapsed;
        RecentSnapshot? last = info.Recent.FirstOrDefault();
        ShowScanStats(last);
        LastCapture.Text = last is null ? "Ещё нет" : $"{Stamp(last.At)} · № {last.Number}";
        int seconds = info.Legacy ? 3600 : info.Interval;
        IntervalLink.Content = $"{(seconds < 3600 ? "30 минут" : seconds == 3600 ? "1 час" : $"{seconds / 3600} часа")}  ›";
        double due = (last?.At ?? 0) + seconds;
        NextCapture.Text = !info.Fresh || info.Paused ? "По запросу" : info.Note == "сканирование" ? "Идёт обход"
            : info.Note == "обход отложен до восстановления доступной памяти" ? "После освобождения ОЗУ"
            : last is null || due <= DateTimeOffset.Now.ToUnixTimeSeconds() ? "По расписанию" : $"≈ {Stamp(due, "HH:mm")}";
        WatchNote.Text = !info.Available ? "Область недоступна. Проверьте подключение диска."
            : info.Paused ? "Опросы и новые обходы приостановлены. Начатый обход завершится штатно."
            : !info.Running ? "Можно создать отдельный снимок или запустить наблюдение."
            : !info.Fresh ? "Проверьте доступность хранилища и обновите состояние."
            : info.Note is "" or "снимок готов" ? "Свободное место проверяется каждую минуту. При изменениях обход может начаться раньше."
            : $"{char.ToUpperInvariant(info.Note[0])}{info.Note[1..]}.";
        WatchNote.Visibility = info.Drives.Length > 1 && info.Fresh && !info.Paused && info.Available
            && info.Note is "" or "сканирование" or "снимок готов" or "в очереди" ? Visibility.Collapsed : Visibility.Visible;
        WatchFooter.Text = info.Legacy
            ? "Работает прежняя версия. Для паузы и смены правил остановите её и запустите наблюдение из этого окна."
            : "Закрытие окна не прерывает фоновое наблюдение. Отдельный ручной обход будет отменён.";
        StartupHint.Text = info.Startup switch
        {
            "installed" when info.Legacy => "Зарегистрирована прежняя версия приложения.",
            "installed" => "Зарегистрирован запуск WasteWatcher с сохранённым набором дисков.",
            "on" => "Зарегистрирован запуск для этой области и текущей учётной записи.",
            "off" => "Запись WasteWatcher в автозапуске отсутствует.",
            "other" => "Автозапуск уже настроен для другой области или копии. Запись защищена от замены.",
            "isolated" => "В отдельном хранилище управление автозапуском отключено.",
            _ => "Windows не предоставила сведения об автозапуске."
        };
        AreaHint.Text = info.Target + (info.Available ? "" : "  ·  Недоступна")
            + (info.Drives.Length > 1 ? "  ·  Для смены основной области отключите дополнительные диски." : "");
        RateHint.Text = info.Legacy ? "Изменение доступно после остановки прежней версии." : "Свободное место проверяется каждую минуту.";
        PlanHint.Text = info.Legacy ? "Прежняя версия использует сбалансированный профиль." : "Одна база для всех областей";
        StorageUsage.Text = $"Занято {Size(info.Used)} из {Size(info.Budget)}  ·  {info.Used / (double)info.Budget:P0}";
        StorageMeter.Value = Math.Min(1, info.Used / (double)info.Budget);
        PinUsage.Text = $"Закреплено снимков — {info.PinnedCount}  ·  {Size(info.PinnedBytes)} из {Size(info.PinBudget)}. " +
            "Входят в общий объём и хранятся до снятия закрепления.";
        RetentionRules.Header = $"До {info.Days} дней  ·  Правила прореживания";
        DatabaseSize.Text = $"Снимков во всех областях — {info.Count}. Файл базы занимает {Size(info.Database)} с учётом индексов, опросов и страниц для повторного использования.";
        var losses = info.Drives.Where(d => d.Loss.HasValue)
            .Select(d => $"{ScopeName(d.Target)}  ·  За последние 5 минут потеряно {Size(d.Loss!.Value)}.").ToArray();
        if (losses.Length > 0)
        {
            SpaceAlert.Message = string.Join(Environment.NewLine, losses);
            if (!_alertActive)
            {
                SpaceAlert.IsOpen = true;
                _alertActive = true;
            }
        }
        else
        {
            _alertActive = false;
            SpaceAlert.IsOpen = false;
        }

        SyncOptions(info);
        UpdatePending();
        ShowActivity(info);
        SetControls();
    }

    private void SyncOptions(ObserverInfo info)
    {
        _syncOptions = true;
        try
        {
            SyncDrives(info);
            StartupSwitch.IsOn = info.Startup is "on" or "installed";
            AlertsSwitch.IsOn = info.Alerts;
            RateChoice.SelectedIndex = Array.IndexOf(_rates, info.Legacy ? 3600 : info.Interval);
            SpeedChoice.SelectedIndex = Array.IndexOf(_speeds, info.Speed);
            SpeedHint.Text = info.Speed switch
            {
                "quiet" => "Меньше нагрузка на процессор, дольше обход.",
                "adaptive" => "Темп зависит от нагрузки на процессор и заряда батареи.",
                _ => "От сети — полная скорость, кроме высокой нагрузки или нехватки памяти. На батарее темп зависит и от заряда."
            };
            PlanChoice.SelectedIndex = Array.IndexOf(_profiles, info.Legacy ? "balanced" : info.Profile);
            if (!AreaChoice.IsDropDownOpen)
            {
                string[] paths = _drives.Append(info.Target).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
                if (!_areas.SequenceEqual(paths))
                {
                    _areas = paths;
                    AreaChoice.ItemsSource = paths.Select(p => Path.GetPathRoot(p) == p ? ScopeName(p) : Path.GetFileName(p))
                        .Append("Выбрать папку…").ToArray();
                }

                AreaChoice.SelectedIndex = Array.FindIndex(_areas, p => string.Equals(info.Target, p, StringComparison.OrdinalIgnoreCase));
            }
        }
        finally
        {
            _syncOptions = false;
        }
    }

    private string[] _drives = [];

    private async Task LoadDrivesAsync()
    {
        try
        {
            _drives = await Task.Run(() => DriveInfo.GetDrives()
                .Where(d => d.DriveType is DriveType.Fixed or DriveType.Removable or DriveType.Ram && d.IsReady)
                .Select(d => d.Name).ToArray());
            if (!_lifetime.IsCancellationRequested && !_choosing && _observer is not null)
            {
                SyncOptions(_observer);
                SetControls();
            }
        }
        catch (Exception error)
        {
            Debug.WriteLine($"Drive list failed: {error.GetType().Name}");
        }
    }

    private void ShowActivity(ObserverInfo info)
    {
        ActivityRows.Children.Clear();
        var rows = info.Drives.SelectMany(d => d.Recent.Select(s =>
            (s.At, Label: $"Сохранён снимок № {s.Number}" + (info.Drives.Length > 1 ? $"  ·  {ScopeName(d.Target)}" : "")))).ToList();
        if (info.Started is double start)
        {
            rows.Add((start, info.Login ? "Автозапуск при входе в Windows" : "Наблюдатель запущен"));
        }

        if (rows.Count == 0)
        {
            ActivityRows.Children.Add(Note("В этой области пока нет снимков."));
        }

        foreach (var row in rows.OrderByDescending(r => r.At).Take(_expanded ? 11 : 3))
        {
            var grid = new Grid { ColumnSpacing = 14, Padding = new Thickness(0, 5, 0, 5) };
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            grid.ColumnDefinitions.Add(new ColumnDefinition());
            grid.Children.Add(new TextBlock { Text = Stamp(row.At), Style = (Style)Shell.Resources["Hint"] });
            var label = Note(row.Label);
            Grid.SetColumn(label, 1);
            grid.Children.Add(label);
            ActivityRows.Children.Add(grid);
        }

        MoreActivity.Visibility = rows.Count > 3 ? Visibility.Visible : Visibility.Collapsed;
        MoreActivity.Content = _expanded ? "Свернуть  ⌃" : "Показать ещё  ⌄";
    }

    private void ToggleActivity(object sender, RoutedEventArgs args)
    {
        _expanded = !_expanded;
        if (_observer is not null)
        {
            ShowActivity(_observer);
        }
    }

    private void OpenOptions(object sender, RoutedEventArgs args)
    {
        Navigation.SelectedItem = SettingsTab;
    }

    private void OpenObserver(object sender, RoutedEventArgs args)
    {
        Navigation.SelectedItem = ObserverTab;
    }

    private async Task<bool> ConfirmAsync(string title, string message, string accept)
    {
        var dialog = new ContentDialog
        {
            XamlRoot = Shell.XamlRoot,
            RequestedTheme = Shell.ActualTheme,
            Title = title,
            Content = message,
            PrimaryButtonText = accept,
            CloseButtonText = "Отмена",
            DefaultButton = ContentDialogButton.Close
        };
        return await dialog.ShowAsync() == ContentDialogResult.Primary;
    }

    private async Task ExecuteAsync(string action, object? value = null)
    {
        if (_observer is not ObserverInfo current || _changing || _lifetime.IsCancellationRequested)
        {
            return;
        }

        _revision++;
        _changing = true;
        Message("");
        SetControls();
        try
        {
            var token = _capture?.Token ?? _lifetime.Token;
            var result = await PythonBridge.ObserverAsync(action, current.Target, value, token);
            if (action == "stop")
            {
                for (int attempt = 0; result.Running && attempt < 10; attempt++)
                {
                    await Task.Delay(500, token);
                    result = await PythonBridge.ObserverAsync("status", null, null, token);
                }
            }

            token.ThrowIfCancellationRequested();
            _observer = result;
            if (action is "capture" or "area" or "start" or "stop")
            {
                await LoadAsync(null);
            }

            Message(action switch
            {
                "capture" => "Снимок сохранён.",
                "area" => "Область выбрана. Запустите наблюдение или создайте снимок вручную.",
                "stop" when result.Running => "Завершаем наблюдение. Проверьте состояние через несколько секунд.",
                "profile" => "Правила применятся при следующей записи в историю.",
                "speed" => "Скорость изменится со следующего обхода.",
                _ => ""
            });
        }
        catch (LowMemoryException)
        {
            Message("Недостаточно оперативной памяти. Снимок не сохранён. Повторите замер позже.");
        }
        catch (ObserverBusyException)
        {
            Message("Наблюдатель ещё занят или уже выполняется обход. Обновите состояние и повторите.");
        }
        catch (OperationCanceledException)
        {
            if (!_lifetime.IsCancellationRequested)
            {
                Message(action == "capture" ? "Запрошена отмена обхода. Уже сохранённый снимок останется в истории." : "Истекло время ожидания. Обновите состояние.");
            }
        }
        catch (Exception error)
        {
            Debug.WriteLine($"Observer {action} failed: {error.GetType().Name}");
            Message("Команду выполнить не удалось. Проверьте доступность локальной папки и обновите состояние.");
        }
        finally
        {
            _changing = false;
            _capture?.Dispose();
            _capture = null;
            if (!_lifetime.IsCancellationRequested && _observer is not null)
            {
                PresentObserver(_observer);
            }
        }
    }

    private async void ToggleWatch(object sender, RoutedEventArgs args)
    {
        if (_observer is ObserverInfo state)
        {
            await ExecuteAsync(!state.Running ? "start" : state.Paused ? "resume" : "pause");
        }
    }

    private async void StopWatch(object sender, RoutedEventArgs args)
    {
        if (await ConfirmAsync("Остановить наблюдение?", "Опросы и текущий фоновый обход прекратятся. История и автозапуск сохранятся.", "Остановить"))
        {
            await ExecuteAsync("stop");
        }
    }

    private async void CaptureClick(object sender, RoutedEventArgs args)
    {
        if (_capture is not null)
        {
            CaptureButton.IsEnabled = false;
            _capture.Cancel();
            return;
        }

        if (_observer is ObserverInfo info && !_changing && !_choosing)
        {
            DriveStatus? drive;
            _choosing = true;
            try
            {
                drive = await PickCaptureDriveAsync(info);
            }
            finally
            {
                _choosing = false;
            }

            if (drive is null || _lifetime.IsCancellationRequested)
            {
                return;
            }

            _capture = CancellationTokenSource.CreateLinkedTokenSource(_lifetime.Token);
            WatchTitle.Text = "Создаём снимок…";
            await ExecuteAsync("capture", drive.Target == info.Target ? null : drive.Target);
        }
    }

    private async void OptionToggled(object sender, RoutedEventArgs args)
    {
        if (!_syncOptions && _observer is not null)
        {
            var toggle = (ToggleSwitch)sender;
            await ExecuteAsync(toggle == StartupSwitch ? "startup" : "alerts", toggle.IsOn);
        }
    }

    private async void OptionChanged(object sender, SelectionChangedEventArgs args)
    {
        var choice = (ComboBox)sender;
        int index = choice.SelectedIndex;
        if (_syncOptions || index < 0)
        {
            return;
        }

        if (choice == ThemeChoice)
        {
            if (index != (int)Shell.RequestedTheme)
            {
                SetTheme((ElementTheme)index);
            }

            return;
        }

        if (_observer is not ObserverInfo info || _changing || _choosing)
        {
            return;
        }

        _choosing = true;
        try
        {
            // Сначала WinUI завершает выбор и закрывает всплывающий список.
            await Task.Yield();
            if (_lifetime.IsCancellationRequested)
            {
                return;
            }

            SetControls();
            if (choice == RateChoice)
            {
                await ExecuteAsync("interval", _rates[index]);
            }
            else if (choice == SpeedChoice)
            {
                await ExecuteAsync("speed", _speeds[index]);
            }
            else if (choice == PlanChoice)
            {
                if (index > Array.IndexOf(_profiles, info.Profile) || await ConfirmAsync("Уменьшить глубину истории?",
                    "При следующей записи старые снимки всех областей могут быть удалены без возможности восстановления. Файлы на диске не изменятся.", "Применить"))
                {
                    await ExecuteAsync("profile", _profiles[index]);
                }
            }
            else if (choice == AreaChoice)
            {
                string path;
                if (index == _areas.Length)
                {
                    var picker = new FolderPicker();
                    WinRT.Interop.InitializeWithWindow.Initialize(picker, WinRT.Interop.WindowNative.GetWindowHandle(this));
                    picker.FileTypeFilter.Add("*");
                    var folder = await picker.PickSingleFolderAsync();
                    if (folder is null)
                    {
                        return;
                    }

                    path = folder.Path;
                }
                else
                {
                    path = _areas[index];
                }

                if (string.Equals(info.Target, path, StringComparison.OrdinalIgnoreCase))
                {
                    return;
                }

                string notice = info.Running ? "Текущее наблюдение остановится. " : "";
                notice += "История сохранится. Наблюдение за новой областью нужно запустить вручную.";
                if (info.Startup is "installed" or "on")
                {
                    notice += " При входе в Windows по-прежнему будет запускаться наблюдение за прежней областью.";
                }

                if (await ConfirmAsync("Выбрать другую область?", path + Environment.NewLine + notice, "Выбрать"))
                {
                    await ExecuteAsync("area", path);
                }
            }
        }
        catch (Exception error)
        {
            Debug.WriteLine($"Option failed: {error.GetType().Name}");
            Message("Ошибка выбора. Укажите доступную локальную папку или диск.");
        }
        finally
        {
            _choosing = false;
            if (!_lifetime.IsCancellationRequested && _observer is not null)
            {
                SyncOptions(_observer);
                SetControls();
            }
        }
    }
}
