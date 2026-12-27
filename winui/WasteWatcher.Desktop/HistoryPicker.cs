using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    private SnapshotChoice[][] _days = [];
    private SnapshotChoice[] _times = [];
    private bool _oldestFirst;
    private bool _choosingStart;
    private bool _hasPins;

    private static string DayLabel(SnapshotChoice snapshot, bool compact)
    {
        DateTime today = DateTime.Today;
        string relative = snapshot.Day == today ? "Сегодня" : snapshot.Day == today.AddDays(-1) ? "Вчера" : "";
        if (compact)
        {
            return relative.Length > 0 ? relative : Stamp(snapshot.At, "dd.MM.yyyy");
        }

        string prefix = relative.Length > 0 ? relative : Stamp(snapshot.At, "ddd");
        return $"{prefix}, {Stamp(snapshot.At, "d MMMM yyyy")}";
    }

    private void ChooseStart(object sender, RoutedEventArgs args)
    {
        if (!_loading && _data?.Comparison is not null)
        {
            _choosingStart = true;
            HistoryFlyout.ShowAt(CompareButton);
        }
    }

    private void OpenHistory(object sender, object args)
    {
        if (_data is not Dashboard data)
        {
            return;
        }

        // Индекс уже отсортирован по времени и номеру. Даты считаем по местному времени снимка.
        int first = _choosingStart ? data.Position + 1 : 0;
        var choices = data.Choices.Skip(first).ToArray();
        _days = choices.GroupBy(snapshot => snapshot.Day)
            .Select(group => group.ToArray()).ToArray();
        var pins = choices.Where(snapshot => snapshot.Pinned).ToArray();
        _hasPins = pins.Length > 0;
        if (_hasPins)
        {
            _days = [pins, .. _days];
        }
        HistoryTitle.Text = _choosingStart ? "Начало периода" : "История снимков";
        string current = SelectedKey(data);
        HistoryDay.ItemsSource = _days.Select((day, i) => _hasPins && i == 0
            ? $"Закреплённые  ·  {pins.Length}" : DayLabel(day[0], false)).ToArray();
        HistoryDay.SelectedIndex = Array.FindIndex(_days, _hasPins ? 1 : 0, day => day.Any(item => item.Key == current));
        ShowTimes();
    }

    private string SelectedKey(Dashboard data)
    {
        return _choosingStart
            ? data.CompareKey ?? data.Choices[data.Position + 1].Key
            : data.Choices[data.Position].Key;
    }

    private void CloseHistory(object sender, object args)
    {
        _choosingStart = false;
    }

    private void ChangeDay(object sender, SelectionChangedEventArgs args)
    {
        ShowTimes();
    }

    private void ToggleOrder(object sender, RoutedEventArgs args)
    {
        _oldestFirst = !_oldestFirst;
        ShowTimes();
    }

    private void ShowTimes()
    {
        int day = HistoryDay.SelectedIndex;
        if (_data is not Dashboard data || day < 0 || day >= _days.Length)
        {
            return;
        }

        _times = _oldestFirst ? _days[day].Reverse().ToArray() : _days[day];
        bool pinned = _hasPins && day == 0;
        DayCount.Text = pinned ? $"Закреплено  ·  {_times.Length}" : $"Снимков за день  ·  {_times.Length}";
        SortTimes.Content = _oldestFirst ? "Сначала ранние ↑" : "Сначала новые ↓";
        Times.ItemsSource = _times.Select(snapshot => pinned
            ? $"{Stamp(snapshot.At, "dd.MM.yyyy  HH:mm:ss")}  ·  № {snapshot.Number}" : snapshot.Label).ToArray();
        string key = SelectedKey(data);
        Times.SelectedIndex = Array.FindIndex(_times, item => item.Key == key);
        Times.ScrollIntoView(Times.SelectedItem ?? Times.Items[0]);
    }

    private async void SelectSnapshot(object sender, ItemClickEventArgs args)
    {
        if (_loading || _data is not Dashboard data || args.ClickedItem is not string label)
        {
            return;
        }

        int index = Times.Items.IndexOf(label);
        if (index < 0 || index >= _times.Length)
        {
            return;
        }
        string key = _times[index].Key;
        string end = _choosingStart ? data.Choices[data.Position].Key : key;
        string? start = _choosingStart ? key : null;
        HistoryFlyout.Hide();
        if (end != data.Choices[data.Position].Key || start != data.CompareKey)
        {
            await LoadAsync(end, start);
        }
    }

    private async void ResetComparison(object sender, RoutedEventArgs args)
    {
        PeriodFlyout.Hide();
        if (_data is Dashboard data)
        {
            await LoadAsync(data.Choices[data.Position].Key);
        }
    }
}
