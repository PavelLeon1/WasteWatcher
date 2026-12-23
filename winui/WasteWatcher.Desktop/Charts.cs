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
        var ink = new SolidColorBrush(Color.FromArgb(255, 19, 139, 202));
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

        bool longPeriod = span >= 86400;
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

    private void SetFolders(FolderGrowth[] folders)
    {
        _folders = folders;
        _selected = null;
        GrowthRows.Children.Clear();
        Split.Visibility = folders.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        MapNote.Text = folders.Length == 0
            ? "Нет данных о росте. Для карты нужны два снимка и хотя бы одна выросшая папка."
            : "Площадь показывает прирост. Выберите участок карты или строку списка для подробностей.";
        foreach (var folder in folders)
        {
            var row = new Button
            {
                HorizontalAlignment = HorizontalAlignment.Stretch,
                HorizontalContentAlignment = HorizontalAlignment.Left,
                Content = Note($"{Delta(folder.Bytes)}    {(folder.Name == folder.Path || folder.Path is "." or "" ? folder.Name : folder.Path)}")
            };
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
        FolderValues.Text = folder.Before is long before && folder.After is long after
            ? $"Было {Size(before)}\nСтало {Size(after)}"
            : "Суммарный прирост остальных папок";
        FolderPath.Text = folder.Path == "." || folder.Path == folder.Name ? "" : folder.Path;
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
        double total = _folders[start..end].Sum(item => item.Bytes);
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
        Color[] colors = [Color.FromArgb(255, 0, 95, 169), Color.FromArgb(255, 0, 112, 115),
            Color.FromArgb(255, 85, 82, 156), Color.FromArgb(255, 48, 96, 139), Color.FromArgb(255, 134, 73, 113)];
        string label = $"{folder.Name}\n{Delta(folder.Bytes)}";
        var tile = new Button
        {
            Width = rect.Width - 3,
            Height = rect.Height - 3,
            MinHeight = 0,
            MinWidth = 0,
            Padding = new Thickness(0),
            Background = new SolidColorBrush(colors[index % colors.Length]),
            Foreground = new SolidColorBrush(Colors.White),
            BorderBrush = new SolidColorBrush(Colors.White),
            BorderThickness = new Thickness(_selected == folder ? 3 : 0),
            Content = rect.Width > 70 && rect.Height > 58
                ? new TextBlock { Text = label, TextTrimming = TextTrimming.CharacterEllipsis, MaxWidth = rect.Width - 14 }
                : null,
            Tag = folder
        };
        AutomationProperties.SetName(tile, label);
        ToolTipService.SetToolTip(tile, label);
        tile.Click += (_, _) => SelectFolder(folder);
        Place(Tiles, tile, rect.X, rect.Y);
    }
}
