using System.Diagnostics;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow : Window
{
    private readonly CancellationTokenSource _lifetime = new();
    private Dashboard? _data;
    private bool _loading;
    private bool _awaitingFirst;

    public MainWindow()
    {
        InitializeComponent();
        Shell.RequestedTheme = ThemePreference.Read();
        ExtendsContentIntoTitleBar = true;
        SetTitleBar(DragArea);
        Closed += (_, _) =>
        {
            _pollTimer.Stop();
            _lifetime.Cancel();
        };
        Shell.Loaded += Start;
    }

    private async void Start(object sender, RoutedEventArgs args)
    {
        Shell.Loaded -= Start;
        Shell.ActualThemeChanged += (_, _) => ApplyTheme();
        ApplyTheme();
        double scale = Shell.XamlRoot.RasterizationScale;
        var bounds = Microsoft.UI.Windowing.DisplayArea.GetFromWindowId(
            AppWindow.Id, Microsoft.UI.Windowing.DisplayAreaFallback.Primary).WorkArea;
        int width = Math.Min((int)(1110 * scale), bounds.Width);
        int height = Math.Min((int)(824 * scale), bounds.Height);
        AppWindow.MoveAndResize(new(bounds.X + (bounds.Width - width) / 2,
            bounds.Y + (bounds.Height - height) / 2, width, height));
        Navigation.SelectedItem = HomeTab;
        StartObserverUpdates();
        await LoadAsync(null);
    }

    private async void RefreshClick(object sender, RoutedEventArgs args)
    {
        await LoadAsync(null);
    }

    private async Task LoadAsync(string? key, string? compare = null)
    {
        if (_loading || _pinning)
        {
            return;
        }

        _loading = true;
        QuickCompare.IsEnabled = PinButton.IsEnabled = false;
        _awaitingFirst = false;
        PendingCard.Visibility = Visibility.Collapsed;
        DriveSelector.IsEnabled = false;
        Refresh.IsEnabled = Picker.IsEnabled = CompareButton.IsEnabled = ResetPeriod.IsEnabled = false;
        Progress.Visibility = Visibility.Visible;
        Status.Visibility = Visibility.Visible;
        Status.Text = "Читаем сохранённые снимки…";
        bool rendering = false;
        var timer = Stopwatch.StartNew();
        try
        {
            Dashboard? result = await PythonBridge.ReadAsync(key, compare, _lifetime.Token, _historyDrive);
            if (_lifetime.IsCancellationRequested)
            {
                return;
            }

            if (result is null)
            {
                _data = null;
                if (_observer is null)
                {
                    ObserverState.Text = "";
                }
                _awaitingFirst = true;
                Status.Text = "Пока нет снимков. Первый снимок появится здесь после полного обхода.";
                ShowPage();
                return;
            }

            rendering = true;
            Present(result);
            _data = result;
            ShowPage();
            SnapshotChoice selected = result.Choices[result.Position];
            UpdatePin(selected);
            string area = result.IsVolume && DriveSelector.Visibility != Visibility.Visible ? result.Area + "  ·  " : "";
            PickerLabel.Text = $"{area}№ {selected.Number}  ·  {DayLabel(selected, true)}  {Stamp(selected.At, "HH:mm")}";
            string full = $"{result.Area} · Снимок № {selected.Number} от {Stamp(result.At, "dd.MM.yyyy HH:mm:ss")}";
            ToolTipService.SetToolTip(Picker, full);
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(Picker, full);
            if (_observer is null)
            {
                ObserverState.Text = result.Active ? "Наблюдатель активен" : "Нет свежего отклика";
                UpdateObserver(result.Active);
            }
            Status.Text = "";
            Status.Visibility = Visibility.Collapsed;
            Debug.WriteLine($"Snapshot loaded in {timer.ElapsedMilliseconds} ms");
        }
        catch (ExpiredSelectionException)
        {
            Status.Text = "Снимок больше недоступен. Остались прежние данные. Обновите список кнопкой справа.";
        }
        catch (OperationCanceledException)
        {
            if (!_lifetime.IsCancellationRequested)
            {
                Status.Text = "Чтение заняло больше 45 секунд. Нажмите «Обновить», чтобы повторить.";
            }
        }
        catch (Exception error)
        {
            Debug.WriteLine($"Snapshot failed: rendering={rendering}, {error.GetType().Name} after {timer.ElapsedMilliseconds} ms");
            if (rendering)
            {
                Status.Text = "Не удалось отобразить снимок. Обновите список или выберите другое время.";
                return;
            }

            Status.Text = error is FileNotFoundException or DirectoryNotFoundException
                ? "Не найдены компоненты Python. Запускайте окно из собранного проекта с окружением .venv."
                : "Не удалось прочитать историю. Возможно, снимок уже удалён при прореживании. Обновите список.";
        }
        finally
        {
            if (!_lifetime.IsCancellationRequested)
            {
                if (_data is null)
                {
                    PickerLabel.Text = "Снимки";
                }

                Refresh.IsEnabled = true;
                QuickCompare.IsEnabled = CompareButton.IsEnabled = _data?.Comparison is not null;
                PinButton.IsEnabled = _data is not null;
                ResetPeriod.IsEnabled = true;
                Picker.IsEnabled = _data is not null;
                Progress.Visibility = Visibility.Collapsed;
                _loading = false;
                DriveSelector.IsEnabled = true;
            }
        }
    }

    private void ToggleTheme(object sender, RoutedEventArgs args)
    {
        SetTheme(Shell.ActualTheme == ElementTheme.Dark ? ElementTheme.Light : ElementTheme.Dark);
    }

    private void SetTheme(ElementTheme theme)
    {
        Shell.RequestedTheme = theme;
        ThemeChoice.SelectedIndex = (int)theme;
        ThemeWarning.Visibility = ThemePreference.Save(Shell.RequestedTheme)
            ? Visibility.Collapsed : Visibility.Visible;
    }

    private void ApplyTheme()
    {
        ThemeIcon.Glyph = Shell.ActualTheme == ElementTheme.Dark ? "\uE706" : "\uE708";
        string action = Shell.ActualTheme == ElementTheme.Dark ? "Включить светлую тему" : "Включить тёмную тему";
        ToolTipService.SetToolTip(ThemeButton, action);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(ThemeButton, action);
        AppWindow.TitleBar.ButtonForegroundColor = Shell.ActualTheme == ElementTheme.Dark
            ? Microsoft.UI.Colors.White : Microsoft.UI.Colors.Black;
        UpdateObserver(_observer is { Fresh: true, Paused: false } || (_observer is null && _data?.Active == true));
        if (Home.Visibility == Visibility.Visible)
        {
            DrawChart();
        }
    }

    private void UpdateObserver(bool active)
    {
        bool dark = Shell.ActualTheme == ElementTheme.Dark;
        var color = active ? (dark ? Microsoft.UI.Colors.MediumAquamarine : Microsoft.UI.Colors.SeaGreen)
            : (dark ? Microsoft.UI.Colors.Khaki : Microsoft.UI.Colors.DarkGoldenrod);
        ObserverDot.Fill = new Microsoft.UI.Xaml.Media.SolidColorBrush(color);
    }

    private static void StackColumns(Grid grid, bool narrow)
    {
        for (int i = 0; i < grid.Children.Count; i++)
        {
            var child = (FrameworkElement)grid.Children[i];
            Grid.SetRow(child, narrow ? i : 0);
            Grid.SetColumn(child, narrow ? 0 : i);
            grid.ColumnDefinitions[i].Width = new GridLength(narrow && i > 0 ? 0 : 1, GridUnitType.Star);
        }

        grid.ColumnSpacing = narrow ? 0 : 10;
        grid.RowSpacing = narrow ? 8 : 0;
    }

    private void ContentSizeChanged(object sender, SizeChangedEventArgs args)
    {
        double width = args.NewSize.Width;
        bool narrow = width < 750;
        if (width <= 0)
        {
            return;
        }
        foreach (FrameworkElement element in new FrameworkElement[] { PickerBar, BackToEvents, ComparisonActions, ObserverBar })
        {
            Grid.SetRow(element, narrow ? 1 : 0);
            Grid.SetColumn(element, narrow ? 0 : 1);
        }

        Picker.Width = Math.Clamp(width - 251, 108, 282);
        ResizeObserver(width);
        StackColumns(Split, width < 685);
        StackColumns(FlowLabel, width < 488);
        StackColumns(EventMetrics, width < 488);
        StackColumns(FolderValues, width < 488);
        StackColumns(BalanceNumbers, width < 556);
        RingScale.Width = width < 480 ? 100 : 132;
        ComparisonActions.HorizontalAlignment = narrow ? HorizontalAlignment.Left : HorizontalAlignment.Stretch;
        ComparisonActions.Orientation = narrow && width >= 340 ? Orientation.Horizontal : Orientation.Vertical;
        PickerBar.HorizontalAlignment = narrow ? HorizontalAlignment.Left : HorizontalAlignment.Right;
        DriveIcon.Visibility = width < 500 ? Visibility.Collapsed : Visibility.Visible;
        ModeLabel.Visibility = Navigation.DisplayMode == NavigationViewDisplayMode.Expanded
            ? Visibility.Visible : Visibility.Collapsed;
        PreviewLabel.Visibility = Shell.ActualWidth < 575 ? Visibility.Collapsed : Visibility.Visible;
    }

    private void Navigate(NavigationView sender, NavigationViewSelectionChangedEventArgs args)
    {
        if (args.SelectedItem is NavigationViewItem item)
        {
            LeaveEvent();
            Heading.Text = item.Content.ToString();
            Title = $"WasteWatcher · {Heading.Text}";
            ShowPage();
            _pollTimer.Interval = TimeSpan.FromSeconds(IsControlPage ? 15 : 60);
            if (item == SettingsTab)
            {
                _ = LoadDrivesAsync();
            }

            if (IsControlPage && _pollTimer.IsEnabled)
            {
                _ = ReadObserverAsync();
            }
            Scroller.ChangeView(null, 0, null, true);
        }
    }

    private void ShowPage()
    {
        Visibility Page(NavigationViewItem tab) =>
            _data is not null && ReferenceEquals(Navigation.SelectedItem, tab) ? Visibility.Visible : Visibility.Collapsed;

        Home.Visibility = Page(HomeTab);
        Events.Visibility = _inEvent ? Visibility.Collapsed : Page(EventsTab);
        Map.Visibility = _inEvent ? Visibility.Visible : Page(MapTab);
        Coverage.Visibility = Page(CoverageTab);
        ObserverBar.Visibility = ObserverPage.Visibility = ReferenceEquals(Navigation.SelectedItem, ObserverTab)
            ? Visibility.Visible : Visibility.Collapsed;
        SettingsPage.Visibility = ReferenceEquals(Navigation.SelectedItem, SettingsTab) ? Visibility.Visible : Visibility.Collapsed;
        HistoryStatus.Visibility = IsControlPage ? Visibility.Collapsed : Visibility.Visible;
        UpdatePending();
        ObserverMessage.Visibility = IsControlPage && ObserverMessage.Text.Length > 0
            ? Visibility.Visible : Visibility.Collapsed;
        PickerBar.Visibility = IsControlPage || _inEvent ? Visibility.Collapsed : Visibility.Visible;
        if (Home.Visibility == Visibility.Visible)
        {
            DrawChart();
        }

        if (Map.Visibility == Visibility.Visible)
        {
            DrawTiles();
        }
    }

    private void OpenEvents(object sender, RoutedEventArgs args)
    {
        Navigation.SelectedItem = EventsTab;
    }

    private void OpenCoverage(object sender, RoutedEventArgs args)
    {
        Navigation.SelectedItem = CoverageTab;
    }

    private void OpenMap(object sender, RoutedEventArgs args)
    {
        Navigation.SelectedItem = MapTab;
    }

    private void Present(Dashboard data)
    {
        TotalLabel.Text = UsedLabel.Text = "";
        DriveTitle.Text = data.IsVolume ? $"Диск {data.Area}" : $"Область наблюдения · {data.Area}";
        Usage.Visibility = Visibility.Collapsed;
        CapacityLabel.Text = $"На диске свободно {Size(data.Free)}";
        if (data.Capacity is long total && total > 0 && total >= data.Free)
        {
            Usage.Visibility = Visibility.Visible;
            Usage.Value = (double)(total - data.Free) / total;
            CapacityLabel.Text = $"Свободно {Size(data.Free)}";
            TotalLabel.Text = $"{Size(total)} всего";
            UsedLabel.Text = $"Занято {Size(total - data.Free)}";
        }

        bool custom = data.CompareKey is not null;
        ResetPeriod.Visibility = custom ? Visibility.Visible : Visibility.Collapsed;
        LossHeading.Text = custom ? "Резкие снижения за выбранный период" : "Резкие снижения за последние 24 часа до снимка";
        string period = "До 24 часов перед снимком";
        if (custom && data.Comparison is Comparison pair)
        {
            period = PeriodLabel(pair.Start, data.At);
            // Срок хранения минутных опросов может быть короче интервала между закреплёнными снимками.
            if (data.Points.Length > 0 && data.Points[0].At > pair.Start)
            {
                string since = Stamp(data.Points[0].At, "dd.MM.yyyy HH:mm");
                period += $"  ·  Опросы доступны с {since}";
                LossHeading.Text = $"Резкие снижения по доступным опросам с {since}";
            }
        }
        ChartNote.Text = data.Points.Length < 2
            ? "Для графика нужно хотя бы два опроса диска."
            : $"{period}  ·  Перерывов в наблюдении — {data.Gaps}";
        PresentCoverage(data);
        _chartLosses = data.Losses.OrderByDescending(item => item.Bytes).Take(2).ToArray();
        Chart.Visibility = data.Points.Length < 2 ? Visibility.Collapsed : Visibility.Visible;
        PresentComparison(data.Comparison, data.At);
        PresentDiagnostics(data);
        _cachedPair = null;
        Episodes.Children.Clear();
        _episodesShown = 0;
        if (data.Losses.Length == 0)
        {
            Episodes.Children.Add(Note(data.Points.Length < 2
                ? "Недостаточно данных." : "В доступных опросах резких снижений нет."));
        }

        AppendEpisodes(data);
    }

    private static TextBlock Note(string text)
    {
        return new TextBlock { Text = text, TextWrapping = TextWrapping.Wrap };
    }

    private void PresentComparison(Comparison? pair, double end)
    {
        SetFolders(pair?.Items ?? [], pair, end);
        ChangeIcon.Glyph = pair?.Breakdown.FreeLoss switch
        {
            > 0 => "\uE74B",
            < 0 => "\uE74A",
            _ => "\uE946"
        };
        FlowLabel.Visibility = pair is null ? Visibility.Collapsed : Visibility.Visible;
        ReasonPanel.Visibility = FlowLabel.Visibility;
        ReasonRows.Children.Clear();
        ToMap.IsEnabled = _folders.Length > 0;
        if (pair is null)
        {
            ChangeLabel.Text = Interval.Text = "Нет предыдущего снимка этой области.";
            Leader.Text = "Для сравнения выберите более поздний снимок.";
            Residual.Text = "";
            return;
        }

        ChangeLabel.Text = pair.Breakdown.FreeLoss switch
        {
            > 0 => $"С {Stamp(pair.Start)} свободного места на {Size(pair.Breakdown.FreeLoss)} меньше",
            < 0 => $"С {Stamp(pair.Start)} свободного места на {Size(-pair.Breakdown.FreeLoss)} больше",
            _ => "Свободное место на диске не изменилось"
        };
        PresentReasons(pair);
        Interval.Text = PeriodLabel(pair.Start, end);
        FlowGrowth.Text = Delta(pair.Grown);
        FlowShrink.Text = Delta(-pair.Shrunk);
        FlowChange.Text = Delta(pair.Change);
        // Если отдельных оценок нет, остаток уже виден в разбивке по категориям.
        Residual.Text = pair.Breakdown.Volume && !pair.Breakdown.Estimates
            ? LocalizeSizes(pair.Links)
            : $"Вне сравнимых папок {Delta(pair.Residual)}. {LocalizeSizes(pair.Links)}".TrimEnd();
        ToolTipService.SetToolTip(Residual, "Системные данные, пропуски и изменения во время обхода.");
    }
}
