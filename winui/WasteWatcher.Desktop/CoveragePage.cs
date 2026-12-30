using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Windows.Foundation;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    private static Grid RowGrid()
    {
        var grid = new Grid { ColumnSpacing = 10 };
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        grid.ColumnDefinitions.Add(new ColumnDefinition());
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        return grid;
    }

    private static void Put(Grid grid, FrameworkElement child, int column)
    {
        Grid.SetColumn(child, column);
        grid.Children.Add(child);
    }

    private void AddAmount(StackPanel parent, string name, long amount, string? icon = null,
        AllocationRow[]? breakdown = null, string? automationId = null)
    {
        bool expandable = breakdown is { Length: > 0 };
        if (parent == BalanceRows)
        {
            parent.Children.Add(new Border { Background = ChartNote.Foreground, Height = 1, Opacity = 0.14 });
        }

        var line = RowGrid();
        if (icon is not null)
        {
            Put(line, new FontIcon { Glyph = icon, FontSize = 16, Opacity = 0.8 }, 0);
        }

        Put(line, Note(name), 1);
        Put(line, new TextBlock
        {
            Text = Size(amount),
            FontWeight = Microsoft.UI.Text.FontWeights.SemiBold,
            VerticalAlignment = VerticalAlignment.Center
        }, 2);
        var arrow = new FontIcon { Glyph = "\uE70D", FontSize = 11, Opacity = expandable ? 1 : 0 };
        Put(line, arrow, 3);

        if (!expandable)
        {
            line.Margin = new Thickness(icon is null ? 0 : 18, 10, 18, 10);
            parent.Children.Add(line);
            return;
        }

        var button = new Button
        {
            Content = line,
            Style = (Style)Application.Current.Resources["SubtleButtonStyle"],
            Padding = new Thickness(17, 9, 17, 9),
            HorizontalAlignment = HorizontalAlignment.Stretch,
            HorizontalContentAlignment = HorizontalAlignment.Stretch
        };
        AutomationProperties.SetAutomationId(button, automationId!);
        var nested = new StackPanel { Margin = new Thickness(44, 0, 0, 0), Visibility = Visibility.Collapsed };
        void Toggle(bool open)
        {
            if (open && nested.Children.Count == 0)
            {
                foreach (var item in breakdown!)
                {
                    AddAmount(nested, item.Name, item.Bytes);
                }
            }

            arrow.Glyph = open ? "\uE70E" : "\uE70D";
            nested.Visibility = open ? Visibility.Visible : Visibility.Collapsed;
            AutomationProperties.SetName(button, $"{name}, {Size(amount)}. {(open ? "Свернуть" : "Развернуть")}");
        }

        Toggle(false);
        button.Click += (_, _) => Toggle(nested.Visibility == Visibility.Collapsed);
        parent.Children.Add(button);
        parent.Children.Add(nested);
    }

    private void DrawCoverage(double fraction)
    {
        RingScale.Visibility = Visibility.Visible;
        Share.Text = fraction.ToString("P1", System.Globalization.CultureInfo.GetCultureInfo("ru-RU"));
        // Две дуги позволяют показать ровно 100 % без разрыва на стыке.
        var figure = new PathFigure { StartPoint = new Point(66, 5), IsClosed = false, IsFilled = false };
        for (double part = 0; part < fraction; part += 0.5)
        {
            double angle = 2 * Math.PI * Math.Min(fraction, part + 0.5);
            figure.Segments.Add(new ArcSegment
            {
                Size = new Windows.Foundation.Size(61, 61),
                Point = new Point(66 + 61 * Math.Sin(angle), 66 - 61 * Math.Cos(angle)),
                SweepDirection = SweepDirection.Clockwise
            });
        }

        var path = new PathGeometry();
        path.Figures.Add(figure);
        RingArc.Data = path;
    }

    private void PresentCoverage(Dashboard data)
    {
        var parts = data.Coverage;
        long used = (data.Capacity ?? 0) - data.Free;
        bool valid = data.IsVolume && data.Capacity.HasValue && data.Free >= 0 &&
            data.Accounted >= 0 && used >= data.Accounted && used - data.Accounted == data.Remainder;
        RingScale.Visibility = Visibility.Collapsed;
        bool consistent = valid && string.IsNullOrEmpty(parts.Warning);
        RestPanel.Visibility = consistent ? Visibility.Visible : Visibility.Collapsed;
        BalanceUsed.Text = valid ? Size(used) : "";
        BalanceHeading.Text = valid ? $"Занято на диске {data.Area}" :
            data.IsVolume ? "Баланс диска недоступен" : $"Папка · {data.Area}";
        Accounted.Text = Size(data.Accounted);
        Remaining.Text = valid ? Size(data.Remainder) : "";
        BalanceWarning.Text = !data.IsVolume ? "Охват всего диска доступен только для снимка корня тома." :
            !valid ? LocalizeSizes(data.Summary) :
            parts.Excluded ? "Дополнительные размеры исключены из-за расхождения с балансом." : "";
        if (valid && !consistent)
        {
            BalanceWarning.Text = $"{BalanceWarning.Text} {LocalizeSizes(parts.Warning)} Процент охвата и остаток скрыты.".Trim();
        }
        BalanceWarning.Visibility = BalanceWarning.Text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        CoverageLink.Text = data.IsVolume ? "Баланс и точность" : "Точность замера папки";
        if (valid && !consistent)
        {
            CoverageLink.Text = "Охват требует уточнения";
        }
        if (consistent && used > 0)
        {
            DrawCoverage((double)data.Accounted / used);
            CoverageLink.Text = $"Учтено {Share.Text} занятого места";
        }

        BalanceRows.Children.Clear();
        AllocationRow[] subset = parts.WindowsApps > 0 && parts.WindowsApps <= parts.Measured
            ? [new AllocationRow("В том числе WindowsApps", parts.WindowsApps)] : [];
        AddAmount(BalanceRows, "Файлы в папках и общие файлы", parts.Measured, "\uE8B7", subset, "FolderBreakdown");
        int direct = parts.Extras.Length <= 3 ? parts.Extras.Length : 2;
        foreach (var row in parts.Extras.Take(direct))
        {
            AddAmount(BalanceRows, row.Name, row.Bytes, row.Name == "Файл подкачки" ? "\uE8AB" : "\uE7B8");
        }

        if (parts.Extras.Length > direct)
        {
            var rest = parts.Extras[direct..];
            AddAmount(BalanceRows, "Другие системные данные", rest.Sum(x => x.Bytes),
                "\uECA5", rest, "SystemBreakdown");
        }

        AccuracyFold.IsExpanded = false;
        SkippedSummary.Text = parts.Skipped > 0 ? $"Путей с пропусками — {parts.Skipped}" : "Пути без пропусков";
        Quality.Text = LocalizeSizes(data.Quality);
        if (parts.Extras.Length > 0 && !data.Extended)
        {
            Quality.Text += "\nРазмеры закрытых файлов взяты из каталогов и могут отставать от изменений.";
        }

        if (consistent && data.Remainder > 0)
        {
            Quality.Text += "\nВ остаток могут входить недоступные файлы и неучтённые метаданные тома.";
        }

        PresentWindows(parts.Windows, consistent && !parts.Excluded);
    }

    private void PresentWindows(WindowsReport? report, bool valid)
    {
        WindowsRows.Children.Clear();
        WindowsFold.IsExpanded = false;
        WindowsFold.Visibility = report is null ? Visibility.Collapsed : Visibility.Visible;
        if (report is null)
        {
            return;
        }

        string source = !report.Included ? "Отдельный замер" : valid ? "Учтено в этом снимке" : "Баланс не подтверждён";
        WindowsDate.Text = $"{source}  ·  {Stamp(report.At, "dd.MM.yyyy HH:mm")}";
        WindowsRows.Children.Add(Note(!report.Included
            ? "Размеры приведены для справки и не вычитаются из остатка."
            : valid ? "Системные данные уже включены в расчёт выше." : "Дополнительные размеры не включены в баланс."));
        void Amount(string label, long? bytes)
        {
            if (bytes is >= 0)
            {
                AddAmount(WindowsRows, label, bytes.Value);
            }
        }

        if (report.Shadow is long allocated && report.System is long system && allocated <= system)
        {
            Amount("Теневые копии · выделено", allocated);
            Amount("Из них использовано", report.ShadowUsed);
            Amount("Другие данные System Volume Information", system - allocated);
        }
        else
        {
            Amount("System Volume Information", report.System);
        }

        Amount("Системные файлы NTFS", report.Ntfs);
        Amount("Структуры каталогов", report.Directories);
        Amount("Потоки и метаданные файлов", report.Streams);
        Amount("Расхождение счётчиков", report.Drift);
    }
}
