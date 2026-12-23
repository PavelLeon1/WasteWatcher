using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Shapes;
using Windows.Foundation;
using Windows.UI;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    private static readonly Color[] _palette = [
        Color.FromArgb(255, 17, 102, 159), Color.FromArgb(255, 22, 110, 117),
        Color.FromArgb(255, 96, 74, 162), Color.FromArgb(255, 146, 81, 50),
        Color.FromArgb(255, 67, 89, 131), Color.FromArgb(255, 123, 59, 110),
        Color.FromArgb(255, 33, 99, 86), Color.FromArgb(255, 64, 82, 147),
        Color.FromArgb(255, 79, 91, 101)
    ];

    private Loss[] _chartLosses = [];
    private FolderGrowth[] _folders = [];
    private FolderGrowth? _selected;

    private void ChartSizeChanged(object sender, SizeChangedEventArgs args)
    {
        DrawChart();
    }

    private void DrawChart()
    {
        Chart.Children.Clear();
        double width = Chart.ActualWidth;
        if (_data?.Points is not { Length: >= 2 } points || width < 165)
        {
            return;
        }

        long min = points.Min(p => p.Free);
        long max = points.Max(p => p.Free);
        double span = Math.Max(1, points[^1].At - points[0].At);
        var ink = new SolidColorBrush(Shell.ActualTheme == ElementTheme.Dark
            ? Color.FromArgb(255, 102, 198, 250) : Color.FromArgb(255, 0, 103, 184));
        var grid = new SolidColorBrush(ChartNote.Foreground is SolidColorBrush brush ? brush.Color : Colors.Gray);
        const int left = 92;
        for (int i = 0; i < 3; i++)
        {
            int y = 16 + 47 * i;
            Chart.Children.Add(new Line { X1 = left, X2 = width, Y1 = y, Y2 = y, Stroke = grid, Opacity = 0.25 });
            if (max != min || i == 1)
            {
                Caption(Size(max - (max - min) * i / 2), 0, y - 10);
            }
        }

        bool longPeriod = Stamp(points[0].At, "yyyyMMdd") != Stamp(points[^1].At, "yyyyMMdd");
        string format = longPeriod && width > 355 ? "dd.MM HH:mm" : longPeriod ? "dd.MM" : "HH:mm";
        Caption(Stamp(points[0].At, format), left - 12, 125);
        Caption(Stamp(points[^1].At, format), width - (format.Length > 5 ? 80 : 40), 125);
        if (width > 355)
        {
            Caption(Stamp(points[0].At + span / 2, format), (width + left) / 2 - (longPeriod ? 40 : 18), 125);
        }

        // Разрыв в опросах нельзя изображать как измеренное изменение.
        var segment = new PointCollection();
        void Paint()
        {
            if (segment.Count == 1)
            {
                Place(Chart, new Ellipse { Width = 6, Height = 6, Fill = ink }, segment[0].X - 3, segment[0].Y - 3);
            }
            else if (segment.Count > 1)
            {
                var area = new PointCollection { new Point(segment[0].X, 110) };
                foreach (Point point in segment)
                {
                    area.Add(point);
                }

                area.Add(new Point(segment[^1].X, 110));
                var shade = new LinearGradientBrush { EndPoint = new Point(0, 1) };
                shade.GradientStops.Add(new GradientStop { Color = ink.Color, Offset = 0 });
                shade.GradientStops.Add(new GradientStop { Color = Color.FromArgb(0, 19, 139, 202), Offset = 1 });
                Chart.Children.Add(new Polygon { Points = area, Fill = shade, Opacity = 0.32 });
                Chart.Children.Add(new Polyline { Points = segment, Stroke = ink, StrokeThickness = 2.5, StrokeLineJoin = PenLineJoin.Round });
            }
        }

        foreach (var point in points)
        {
            if (point.Gap)
            {
                Paint();
                segment = new PointCollection();
            }

            double x = left + (width - left - 3) * (point.At - points[0].At) / span;
            double y = max == min ? 63 : 16 + 94.0 * (max - point.Free) / (max - min);
            segment.Add(new Point(x, y));
        }

        Paint();
        // Показываем два крупнейших снижения, если подписи не пересекаются.
        double previousX = double.NegativeInfinity;
        foreach (Loss loss in _chartLosses)
        {
            if (width < 270 || loss.MinimumAt < points[0].At || loss.MinimumAt > points[^1].At)
            {
                continue;
            }

            double x = Math.Clamp(left + (width - left - 3) * (loss.MinimumAt - points[0].At) / span - 45, left, width - 95);
            if (Math.Abs(previousX - x) < 98)
            {
                continue;
            }

            var marker = new Button
            {
                Content = $"−{Size(loss.Bytes)}",
                FontSize = 12,
                Padding = new Thickness(7, 2, 7, 2),
                MinHeight = 24
            };
            AutomationProperties.SetAutomationId(marker, $"ChartLoss{Array.IndexOf(_data.Losses, loss)}");
            ToolTipService.SetToolTip(marker, $"Показать событие · {Stamp(loss.MinimumAt)}");
            marker.Click += async (_, _) =>
            {
                Navigation.SelectedItem = EventsTab;
                await OpenEventAsync(loss);
            };
            double y = max == min ? 32 : 16 + 94.0 * (max - loss.FreeLow) / (max - min) - 30;
            Place(Chart, marker, x, y < 0 ? y + 38 : Math.Min(y, 86));
            previousX = x;
        }
    }

    private void Caption(string label, double x, double y)
    {
        Place(Chart, new TextBlock { Text = label, FontSize = 12, Opacity = 0.8 }, x, y);
    }

    private static void Place(Canvas canvas, UIElement element, double x, double y)
    {
        Canvas.SetLeft(element, x);
        Canvas.SetTop(element, y);
        canvas.Children.Add(element);
    }

    private void SetFolders(FolderGrowth[] folders, Comparison? comparison = null, double end = 0)
    {
        _folders = folders;
        _selected = null;
        GrowthRows.Children.Clear();
        Tiles.Children.Clear();
        Split.Visibility = DetailCard.Visibility = MapHint.Visibility =
            folders.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        MapNote.Text = folders.Length == 0
            ? "Для карты нужны два снимка и хотя бы одна выросшая папка."
            : comparison is null ? "Рост папок" :
                $"Рост папок   {Delta(comparison.Grown)}     ·     {Stamp(comparison.Start)} — {Stamp(end)}";
        MapHint.Text = "Площадь плитки показывает рост за период." +
            (comparison is { Shrunk: > 0 } ? $" Другие папки уменьшились на {Size(comparison.Shrunk)}." : "");
        Tiles.Height = Math.Max(265, 43 * folders.Length + 44);
        // Последняя строка объединяет остальные папки и может быть крупнее первой.
        long maximum = folders.Length == 0 ? 1 : Math.Max(1L, folders.Max(item => item.Bytes));
        for (int i = 0; i < folders.Length; i++)
        {
            var folder = folders[i];
            var content = RowGrid();
            var name = new TextBlock { Text = folder.Name, TextTrimming = TextTrimming.CharacterEllipsis };
            var indicator = new Grid { Height = 4 };
            double share = (double)folder.Bytes / maximum;
            indicator.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(share, GridUnitType.Star) });
            indicator.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1 - share, GridUnitType.Star) });
            indicator.Children.Add(new Border
            {
                Background = new SolidColorBrush(_palette[i % _palette.Length]),
                CornerRadius = new CornerRadius(2)
            });
            var labels = new StackPanel { Spacing = 5 };
            labels.Children.Add(name);
            labels.Children.Add(indicator);
            Put(content, labels, 1);
            Put(content, new TextBlock
            {
                Text = Delta(folder.Bytes),
                FontWeight = Microsoft.UI.Text.FontWeights.SemiBold,
                VerticalAlignment = VerticalAlignment.Center
            }, 2);
            Put(content, new FontIcon { Glyph = "\uE73E", FontSize = 13 }, 3);
            var row = new Button
            {
                Style = (Style)Application.Current.Resources["SubtleButtonStyle"],
                Padding = new Thickness(3, 5, 12, 5),
                HorizontalAlignment = HorizontalAlignment.Stretch,
                HorizontalContentAlignment = HorizontalAlignment.Stretch,
                Tag = folder,
                Content = content
            };
            AutomationProperties.SetAutomationId(row, $"Growth{i}");
            AutomationProperties.SetName(row, $"{folder.Name}  {Delta(folder.Bytes)}");
            ToolTipService.SetToolTip(row, folder.Path.Length > 0 ? folder.Path : folder.Name);
            row.Click += (_, _) => SelectFolder(folder);
            GrowthRows.Children.Add(row);
        }

        if (folders.Length > 0)
        {
            SelectFolder(folders[0]);
        }
    }

    private void SelectFolder(FolderGrowth folder)
    {
        _selected = folder;
        FolderName.Text = folder.Name;
        FolderDelta.Text = Delta(folder.Bytes);
        FolderBefore.Text = folder.Before is long before ? Size(before) : "—";
        FolderAfter.Text = folder.After is long after ? Size(after) : "—";
        FolderPath.Text = folder.Path switch
        {
            "" => "Суммарный прирост остальных папок",
            "." => "Файлы в корне",
            _ => folder.Path.Replace('/', '\\')
        };
        foreach (Button row in GrowthRows.Children)
        {
            bool selected = ReferenceEquals(row.Tag, folder);
            var content = (Grid)row.Content;
            content.Children[^1].Opacity = selected ? 1 : 0;
            row.Background = selected ? new SolidColorBrush(Color.FromArgb(36, 54, 158, 238)) : null;
        }

        foreach (Button button in Tiles.Children)
        {
            button.BorderThickness = new Thickness(ReferenceEquals(button.Tag, folder) ? 3 : 0);
        }
    }

    private void TilesSizeChanged(object sender, SizeChangedEventArgs args)
    {
        DrawTiles();
    }

    private void DrawTiles()
    {
        Tiles.Children.Clear();
        if (_folders.Length > 0 && Tiles.ActualWidth > 0)
        {
            Partition(0, _folders.Length, new Rect(0, 0, Tiles.ActualWidth, Tiles.Height));
        }
    }

    private void Partition(int start, int end, Rect rect)
    {
        if (end == start + 1)
        {
            AddTile(start, rect);
            return;
        }

        // Делим длинную сторону по весу двух групп, близких по сумме.
        double total = 0;
        for (int i = start; i < end; i++)
        {
            total += _folders[i].Bytes;
        }
        double weight = _folders[start].Bytes;
        int split = start + 1;
        while (split < end - 1 && weight + _folders[split].Bytes / 2.0 < total / 2)
        {
            weight += _folders[split++].Bytes;
        }

        var (x, y, w, h) = (rect.X, rect.Y, rect.Width, rect.Height);
        if (w >= h)
        {
            double cut = w * weight / total;
            Partition(start, split, new Rect(x, y, cut, h));
            Partition(split, end, new Rect(x + cut, y, w - cut, h));
        }
        else
        {
            double cut = h * weight / total;
            Partition(start, split, new Rect(x, y, w, cut));
            Partition(split, end, new Rect(x, y + cut, w, h - cut));
        }
    }

    private void AddTile(int index, Rect rect)
    {
        if (rect.Width < 5 || rect.Height < 5)
        {
            return;
        }

        var folder = _folders[index];
        string label = $"{folder.Name}\n{Delta(folder.Bytes)}";
        var caption = new TextBlock
        {
            Text = rect.Height < 54 || rect.Width < 89 ? folder.Name : label,
            Margin = new Thickness(6, 0, 0, 6),
            FontSize = rect.Width < 100 ? 12 : 14,
            FontWeight = Microsoft.UI.Text.FontWeights.SemiBold,
            TextTrimming = TextTrimming.CharacterEllipsis,
            MaxWidth = Math.Max(0, rect.Width - 16)
        };
        var tile = new Button
        {
            Width = rect.Width - 3,
            Height = rect.Height - 3,
            MinHeight = 0,
            MinWidth = 0,
            Padding = new Thickness(0),
            Background = new SolidColorBrush(_palette[index % _palette.Length]),
            Foreground = new SolidColorBrush(Colors.White),
            BorderBrush = new SolidColorBrush(Colors.White),
            BorderThickness = new Thickness(_selected == folder ? 3 : 0),
            HorizontalContentAlignment = HorizontalAlignment.Left,
            VerticalContentAlignment = VerticalAlignment.Bottom,
            CornerRadius = new CornerRadius(5),
            Content = rect.Width >= 54 && rect.Height >= 34 ? caption : null,
            Tag = folder
        };
        AutomationProperties.SetAutomationId(tile, $"Tile{index}");
        AutomationProperties.SetName(tile, label);
        ToolTipService.SetToolTip(tile, label);
        tile.Click += (_, _) => SelectFolder(folder);
        Place(Tiles, tile, rect.X, rect.Y);
    }
}
