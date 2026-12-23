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

    public MainWindow()
    {
        InitializeComponent();
        ExtendsContentIntoTitleBar = true;
        SetTitleBar(DragArea);
        Closed += (_, _) => _lifetime.Cancel();
        Shell.Loaded += Start;
    }

    private async void Start(object sender, RoutedEventArgs args)
    {
        Shell.Loaded -= Start;
        double scale = Shell.XamlRoot.RasterizationScale;
        var bounds = Microsoft.UI.Windowing.DisplayArea.GetFromWindowId(
            AppWindow.Id, Microsoft.UI.Windowing.DisplayAreaFallback.Primary).WorkArea;
        int width = Math.Min((int)(1110 * scale), bounds.Width);
        int height = Math.Min((int)(824 * scale), bounds.Height);
        AppWindow.MoveAndResize(new(bounds.X + (bounds.Width - width) / 2,
            bounds.Y + (bounds.Height - height) / 2, width, height));
        Navigation.SelectedItem = HomeTab;
        await LoadAsync(null);
    }

    private async void RefreshClick(object sender, RoutedEventArgs args)
    {
        await LoadAsync(null);
    }

    private async Task LoadAsync(string? key, string? compare = null)
    {
        if (_loading)
        {
            return;
        }

        _loading = true;
        Refresh.IsEnabled = Picker.IsEnabled = CompareButton.IsEnabled = ResetPeriod.IsEnabled = false;
        Progress.Visibility = Visibility.Visible;
        Status.Text = "Читаем сохранённые снимки…";
        var timer = Stopwatch.StartNew();
        try
        {
            Dashboard? result = await PythonBridge.ReadAsync(key, compare, _lifetime.Token);
            if (_lifetime.IsCancellationRequested)
            {
                return;
            }

            if (result is null)
            {
                _data = null;
                ShowPage();
                Status.Text = "Пока нет снимков. Дождитесь полного обхода в WasteWatcher и нажмите «Обновить».";
                return;
            }

            Present(result);
            _data = result;
            ShowPage();
            string state = result.Active ? "Наблюдатель на связи" : "Нет свежего отклика наблюдателя";
            SnapshotChoice selected = result.Choices[result.Position];
            PickerLabel.Text = $"{DayLabel(selected, true)}   ·   {Stamp(selected.At, "HH:mm")}";
            Status.Text = $"Снимок № {selected.Number} от {Stamp(result.At, "dd.MM.yyyy HH:mm")}  ·  {state} на {DateTime.Now:HH:mm}";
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
            Debug.WriteLine($"Read failed: {error.GetType().Name} after {timer.ElapsedMilliseconds} ms");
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
                CompareButton.IsEnabled = _data?.Comparison is not null;
                ResetPeriod.IsEnabled = true;
                Picker.IsEnabled = _data is not null;
                Progress.Visibility = Visibility.Collapsed;
                _loading = false;
            }
        }
    }

    private void ContentSizeChanged(object sender, SizeChangedEventArgs args)
    {
        bool narrow = args.NewSize.Width < 700;
        foreach (FrameworkElement element in new FrameworkElement[] { PickerBar, BackToEvents, Investigate, DetailCard })
        {
            Grid.SetRow(element, narrow ? 1 : 0);
            Grid.SetColumn(element, narrow ? 0 : 1);
        }

        DetailCard.Width = narrow ? double.NaN : 266;
        Investigate.HorizontalAlignment = narrow ? HorizontalAlignment.Left : HorizontalAlignment.Stretch;
        PickerBar.HorizontalAlignment = narrow ? HorizontalAlignment.Left : HorizontalAlignment.Stretch;
        DriveIcon.Visibility = narrow ? Visibility.Collapsed : Visibility.Visible;
        ModeLabel.Visibility = Navigation.DisplayMode == NavigationViewDisplayMode.Expanded
            ? Visibility.Visible : Visibility.Collapsed;
    }

    private void Navigate(NavigationView sender, NavigationViewSelectionChangedEventArgs args)
    {
        if (args.SelectedItem is NavigationViewItem item)
        {
            LeaveEvent();
            Heading.Text = item.Content.ToString();
            Title = $"WasteWatcher · {Heading.Text}";
            ShowPage();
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
        DriveTitle.Text = data.IsVolume ? $"Диск {data.Area}" : $"Область наблюдения · {data.Area}";
        Usage.Visibility = Visibility.Collapsed;
        CapacityLabel.Text = $"На диске свободно {Size(data.Free)}";
        if (data.Capacity is long total && total > 0 && total >= data.Free)
        {
            Usage.Visibility = Visibility.Visible;
            Usage.Value = (double)(total - data.Free) / total;
            CapacityLabel.Text = $"Свободно {Size(data.Free)} из {Size(total)}   ·   Занято {Size(total - data.Free)}";
        }

        bool custom = data.CompareKey is not null;
        ResetPeriod.Visibility = custom ? Visibility.Visible : Visibility.Collapsed;
        LossHeading.Text = custom ? "Резкие снижения за выбранный период" : "Резкие снижения за последние 24 часа до снимка";
        string period = custom && data.Comparison is Comparison pair
            ? $"{Stamp(pair.Start)} — {Stamp(data.At)}"
            : "До 24 часов перед снимком";
        ChartNote.Text = data.Points.Length < 2
            ? "Для графика нужно хотя бы два опроса диска."
            : $"{period}  ·  Перерывов в наблюдении — {data.Gaps}";
        BalanceHeading.Text = data.IsVolume ? LocalizeSizes(data.Summary) : $"Учтено в папке {Size(data.Accounted)}";
        Balance.Text = data.IsVolume ? LocalizeSizes(data.Details) : "Охват всего диска можно рассчитать только по снимку корня тома.";
        Quality.Text = LocalizeSizes(data.Quality);
        ShowCoverage.Content = "Посмотреть охват замера";
        if (data.IsVolume && data.Capacity is long capacity && capacity > data.Free && data.Accounted <= capacity - data.Free)
        {
            double share = 100.0 * data.Accounted / (capacity - data.Free);
            ShowCoverage.Content = $"Учтено {share:F1} % занятого места  ›";
        }

        PresentComparison(data.Comparison, data.At);
        PresentDiagnostics(data);
        _cachedPair = null;
        Episodes.Children.Clear();
        if (data.Losses.Length == 0)
        {
            Episodes.Children.Add(Note(data.Points.Length < 2
                ? "Недостаточно данных." : "В доступных опросах резких снижений нет."));
        }

        AppendEpisodes(data.Losses);
    }

    private static TextBlock Note(string text)
    {
        return new TextBlock { Text = text, TextWrapping = TextWrapping.Wrap };
    }

    private void PresentComparison(Comparison? pair, double end)
    {
        SetFolders(pair?.Items ?? []);
        ToMap.IsEnabled = _folders.Length > 0;
        if (pair is null)
        {
            ChangeLabel.Text = Interval.Text = "Нет предыдущего снимка этой области.";
            Leader.Text = "Для сравнения выберите более поздний снимок.";
            FlowLabel.Text = Residual.Text = "";
            return;
        }

        ChangeLabel.Text = pair.Change switch
        {
            > 0 => $"С {Stamp(pair.Start)} занято на {Size(pair.Change)} больше",
            < 0 => $"С {Stamp(pair.Start)} занято на {Size(-pair.Change)} меньше",
            _ => "Занятое место на диске не изменилось"
        };
        Leader.Text = _folders.Length > 0
            ? $"Самый большой прирост — {_folders[0].Name}  {Delta(_folders[0].Bytes)}"
            : "В сравнимых папках роста нет.";
        Interval.Text = $"{Stamp(pair.Start)} — {Stamp(end)}";
        FlowLabel.Text = $"Изменение на диске {Delta(pair.Change)}\nРост в папках {Delta(pair.Grown)}     Уменьшение {Delta(-pair.Shrunk)}";
        Residual.Text = $"Вне сравнимых папок {Delta(pair.Residual)}. Сюда могут входить системные данные, пропуски и изменения за время обхода.\n{LocalizeSizes(pair.Links)}".TrimEnd();
    }
}
