using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    // Выбор в заголовке меняет только просмотр, а не состав фонового наблюдения.
    private string? _historyDrive;
    private string[] _historyTargets = [];
    private string[] _optionDrives = [];
    private readonly Dictionary<string, TextBlock> _driveSummaries = [];
    private readonly List<ToggleSwitch> _driveSwitches = [];

    private void UpdatePending()
    {
        PendingCard.Visibility = Visibility.Collapsed;
        if (!_awaitingFirst || IsControlPage || _observer is null)
        {
            return;
        }

        var target = _observer.Drives.FirstOrDefault(d => d.Target == (_historyDrive ?? _observer.Target));
        if (target is null)
        {
            return;
        }

        string state = !target.Available ? "Диск недоступен" : !_observer.Running ? "Наблюдение остановлено"
            : !_observer.Fresh ? "Нет свежего отклика" : _observer.Paused ? "Наблюдение на паузе"
            : target.Note == "сканирование" ? "Создаётся первый снимок"
            : target.Note == "в очереди" ? "Ожидает завершения обхода другого диска" : "Ожидается первый обход";
        PendingTitle.Text = $"{ScopeName(target.Target)}  ·  {state}";
        PendingDetails.Text = target.Free is long free && target.SampleAt is double at
            ? $"Свободно {Size(free)}  ·  Последний опрос {Stamp(at, "dd.MM HH:mm:ss")}"
            : "Данных о свободном месте пока нет.";
        PendingCard.Visibility = Visibility.Visible;
    }

    private void SyncDrives(ObserverInfo info)
    {
        string[] targets = info.Drives.Select(drive => drive.Target).ToArray();
        if (!_historyTargets.SequenceEqual(targets))
        {
            _historyTargets = targets;
            DriveSelector.ItemsSource = targets.Select(path =>
                Path.GetPathRoot(path) == path ? ScopeName(path) : "Папка").ToArray();
            DriveSelector.Visibility = DriveCard.Visibility = targets.Length > 1 ? Visibility.Visible : Visibility.Collapsed;
            DriveRows.Children.Clear();
            _driveSummaries.Clear();
            foreach (var drive in info.Drives)
            {
                AddDriveRow(drive.Target);
            }

            if (_historyDrive is not null && !targets.Contains(_historyDrive))
            {
                _historyDrive = null;
                _data = null;
                ShowPage();
                _ = LoadAsync(null);
            }
        }

        DriveSelector.SelectedIndex = _historyDrive is null ? 0 : Array.IndexOf(targets, _historyDrive);
        foreach (var drive in info.Drives)
        {
            string status = !drive.Available ? "Исходный том недоступен" : !info.Running ? "Остановлено"
                : !info.Fresh ? "Нет отклика" : info.Paused ? "Пауза"
                : drive.Note == "сканирование" ? "Идёт обход" : drive.Note == "в очереди" ? "В очереди"
                : drive.Note is "" or "снимок готов" ? "Под наблюдением" : drive.Note;
            string sample = drive.Free is long free && drive.SampleAt is double at
                ? $"Свободно {Size(free)}  ·  {Stamp(at, "dd.MM HH:mm")}" : "Ожидается первый опрос";
            string last = drive.Recent.FirstOrDefault() is RecentSnapshot snap
                ? $"№ {snap.Number} от {Stamp(snap.At)}" : "Снимков пока нет";
            if (drive.Recent.FirstOrDefault()?.Stats is ScanStats stats)
            {
                last += $"  ·  {stats.Kind}  ·  {ScanTime(stats.ElapsedMs)}";
                if (stats.Reused > 0)
                {
                    last += $"\n{SavedReads(stats)}";
                }
            }

            _driveSummaries[drive.Target].Text = $"{status}  ·  {sample}\n{last}";
        }

        string[] options = _drives.Concat(targets.Skip(1))
            .Where(d => !string.Equals(Path.GetPathRoot(info.Target), d, StringComparison.OrdinalIgnoreCase))
            .Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
        if (!_optionDrives.SequenceEqual(options))
        {
            _optionDrives = options;
            AdditionalDrives.Children.Clear();
            _driveSwitches.Clear();
            foreach (string path in options)
            {
                string name = ScopeName(path);
                var toggle = new ToggleSwitch
                {
                    OnContent = "Вкл.",
                    OffContent = "Выкл.",
                    Tag = path
                };
                AutomationProperties.SetAutomationId(toggle, $"WatchDrive{path[0]}");
                AutomationProperties.SetName(toggle, name);
                toggle.Toggled += DriveToggled;
                _driveSwitches.Add(toggle);
                var row = new Grid { ColumnSpacing = 14 };
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
                row.ColumnDefinitions.Add(new ColumnDefinition());
                row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
                row.Children.Add(new FontIcon { Glyph = "\uEDA2", FontSize = 18 });
                var label = Note(name);
                label.VerticalAlignment = VerticalAlignment.Center;
                Grid.SetColumn(label, 1);
                Grid.SetColumn(toggle, 2);
                row.Children.Add(label);
                row.Children.Add(toggle);
                AdditionalDrives.Children.Add(row);
            }
        }

        foreach (ToggleSwitch toggle in _driveSwitches)
        {
            toggle.IsOn = targets.Contains((string)toggle.Tag, StringComparer.OrdinalIgnoreCase);
        }

        AdditionalHint.Text = info.Legacy ? "Для подключения дисков перезапустите наблюдение из WinUI."
            : options.Length == 0 ? "Других доступных локальных дисков нет."
            : "При отключении диска его история сохранится. Автозапуск останется прежним.";
    }

    private void AddDriveRow(string target)
    {
        var row = new Grid { ColumnSpacing = 12 };
        row.ColumnDefinitions.Add(new ColumnDefinition());
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        var text = new StackPanel { Spacing = 3 };
        text.Children.Add(Note(ScopeName(target)));
        var summary = new TextBlock { Style = (Style)Shell.Resources["Hint"] };
        AutomationProperties.SetAutomationId(summary, $"DriveStatus{target[0]}");
        _driveSummaries.Add(target, summary);
        text.Children.Add(summary);
        row.Children.Add(text);
        var button = new HyperlinkButton { Content = "История  ›", Tag = target, VerticalAlignment = VerticalAlignment.Center };
        AutomationProperties.SetName(button, $"История · {ScopeName(target)}");
        AutomationProperties.SetAutomationId(button, $"DriveHistory{target[0]}");
        button.Click += OpenDriveHistory;
        Grid.SetColumn(button, 1);
        row.Children.Add(button);
        DriveRows.Children.Add(row);
    }

    private async void OpenDriveHistory(object sender, RoutedEventArgs args)
    {
        if (!_loading && !_changing && sender is HyperlinkButton { Tag: string target })
        {
            _historyDrive = target == _observer?.Target ? null : target;
            _syncOptions = true;
            DriveSelector.SelectedIndex = Array.IndexOf(_historyTargets, target);
            _syncOptions = false;
            _data = null;
            Navigation.SelectedItem = HomeTab;
            await LoadAsync(null);
        }
    }

    private async void SelectHistoryDrive(object sender, SelectionChangedEventArgs args)
    {
        int index = DriveSelector.SelectedIndex;
        if (_syncOptions || _loading || index < 0 || index >= _historyTargets.Length)
        {
            return;
        }

        _historyDrive = index == 0 ? null : _historyTargets[index];
        _data = null;
        ShowPage();
        await Task.Yield();
        if (!_lifetime.IsCancellationRequested)
        {
            await LoadAsync(null);
        }
    }

    private async void DriveToggled(object sender, RoutedEventArgs args)
    {
        if (_syncOptions || _changing || _choosing || _observer is null || sender is not ToggleSwitch toggle)
        {
            return;
        }

        bool add = toggle.IsOn;
        string path = (string)toggle.Tag;
        _choosing = true;
        try
        {
            string message = add
                ? "Свободное место будет проверяться каждую минуту. Полный обход начнётся в порядке очереди."
                : "Обход этого диска будет отменён. Сохранённые снимки останутся в общей истории.";
            if (await ConfirmAsync($"{(add ? "Подключить" : "Отключить")} диск {path[..2]}?", message,
                add ? "Подключить" : "Отключить"))
            {
                await ExecuteAsync(add ? "addDrive" : "removeDrive", path);
            }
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

    private async Task<DriveStatus?> PickCaptureDriveAsync(ObserverInfo info)
    {
        var drives = info.Drives.Where(drive => drive.Available).ToArray();
        if (drives.Length <= 1)
        {
            return drives.FirstOrDefault();
        }

        var choice = new ComboBox
        {
            ItemsSource = drives.Select(drive => ScopeName(drive.Target)).ToArray(),
            SelectedIndex = 0,
            HorizontalAlignment = HorizontalAlignment.Stretch,
            ItemContainerStyle = (Style)Shell.Resources["ChoiceItem"]
        };
        AutomationProperties.SetName(choice, "Область снимка");
        var dialog = new ContentDialog
        {
            XamlRoot = Shell.XamlRoot,
            RequestedTheme = Shell.ActualTheme,
            Title = "Создать снимок",
            Content = choice,
            PrimaryButtonText = "Начать обход",
            CloseButtonText = "Отмена"
        };
        return await dialog.ShowAsync() == ContentDialogResult.Primary && choice.SelectedIndex >= 0
            ? drives[choice.SelectedIndex] : null;
    }
}
