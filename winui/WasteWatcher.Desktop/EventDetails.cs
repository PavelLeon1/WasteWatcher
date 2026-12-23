using System.Diagnostics;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    // В памяти остаётся только сводка последней пары. При обновлении истории она сбрасывается.
    private sealed record EventPair(SnapshotChoice Before, SnapshotChoice After, Comparison Changes,
        int Gaps, int Events, string Quality);

    private EventPair? _cachedPair;
    private CancellationTokenSource? _eventRead;
    private bool _inEvent;
    private double _eventsOffset;

    private void MoreEpisodesClick(object sender, RoutedEventArgs args)
    {
        if (_data is Dashboard data && !_loading)
        {
            AppendEpisodes(data.Losses);
        }
    }

    private static string EventTime(Loss loss, double at)
    {
        return Stamp(at, Stamp(loss.Start, "yyyyMMdd") == Stamp(at, "yyyyMMdd") ? "HH:mm:ss" : "dd.MM HH:mm:ss");
    }

    private void AppendEpisodes(Loss[] losses)
    {
        // Для длинного периода создаём элементы списка по мере просмотра.
        int next = Episodes.Children.Count;
        foreach (Loss loss in losses.Skip(next).Take(8))
        {
            string recovery = loss.Recovered is double at
                ? $"Вернулось ≥ 90 % к {EventTime(loss, at)}"
                : "Быстрый возврат не отмечен";
            var row = new Grid { ColumnSpacing = 12 };
            row.ColumnDefinitions.Add(new ColumnDefinition());
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            var label = Note($"{Stamp(loss.Start, "dd.MM HH:mm:ss")} — {EventTime(loss, loss.MinimumAt)}     −{Size(loss.Bytes)}");
            var extra = Note(recovery);
            extra.Opacity = 0.75;
            extra.FontSize = 13;
            var text = new StackPanel { Spacing = 3 };
            text.Children.Add(label);
            text.Children.Add(extra);
            var arrow = new FontIcon { Glyph = "\uE76C", FontSize = 13 };
            Grid.SetColumn(arrow, 1);
            row.Children.Add(text);
            row.Children.Add(arrow);
            var button = new Button
            {
                Content = row,
                HorizontalAlignment = HorizontalAlignment.Stretch,
                HorizontalContentAlignment = HorizontalAlignment.Stretch,
                Padding = new Thickness(14, 9, 14, 9)
            };
            AutomationProperties.SetAutomationId(button, $"Episode{next++}");
            AutomationProperties.SetName(button, $"{label.Text}. {recovery}. Открыть детали");
            button.Click += async (_, _) => await OpenEventAsync(loss);
            Episodes.Children.Add(button);
        }

        MoreEpisodes.Visibility = next < losses.Length ? Visibility.Visible : Visibility.Collapsed;
    }

    private async Task OpenEventAsync(Loss loss)
    {
        if (_loading || _inEvent || _data is not Dashboard data)
        {
            return;
        }

        _eventsOffset = Scroller.VerticalOffset;
        _inEvent = true;
        Heading.Text = "Детали события";
        Title = $"WasteWatcher · {Heading.Text}";
        PickerBar.Visibility = Status.Visibility = Visibility.Collapsed;
        BackToEvents.Visibility = EventPanel.Visibility = Visibility.Visible;
        EventAccuracy.Visibility = MapNote.Visibility = Visibility.Collapsed;
        EventAccuracy.IsExpanded = false;
        SetFolders([]);
        EventAmount.Text = $"{Stamp(loss.Start, "dd.MM.yyyy")}   ·   Свободного места стало на {Size(loss.Bytes)} меньше";
        EventTimes.Text = $"Начало {Stamp(loss.Start, "HH:mm:ss")}  ·  Свободно {Size(loss.FreeBefore)}\n" +
            $"Порог 512 МиБ достигнут в {EventTime(loss, loss.Detected)}  ·  Минимум {Size(loss.FreeLow)} в {EventTime(loss, loss.MinimumAt)}";
        EventRecovery.Text = loss.Recovered is double at
            ? $"К {EventTime(loss, at)} вернулось не менее 90 % потерянного места."
            : "За 5 минут после достижения порога возврат 90 % места в доступных опросах не зафиксирован.";
        PresentRelatedTrace(data, loss);
        EventPeriod.Text = "Изменения в папках";
        EventExplanation.Text = "Сравниваем ближайшие полные снимки…";
        ShowPage();
        Scroller.ChangeView(null, 0, null, true);
        BackToEvents.Focus(FocusState.Programmatic);
        if (loss.BeforeKey is null || loss.AfterKey is null)
        {
            EventExplanation.Text = "Нет двух полных снимков по обе стороны снижения. По опросам диска определить папку нельзя.";
            return;
        }

        using var request = CancellationTokenSource.CreateLinkedTokenSource(_lifetime.Token);
        _eventRead = request;
        var timer = Stopwatch.StartNew();
        try
        {
            EventPair? pair = Matches(_cachedPair, loss) ? _cachedPair : ExtractPair(data, loss);
            if (pair is null)
            {
                EventProgress.Visibility = Visibility.Visible;
                Dashboard? loaded = await PythonBridge.ReadAsync(loss.AfterKey, loss.BeforeKey, request.Token);
                request.Token.ThrowIfCancellationRequested();
                pair = loaded is null ? null : ExtractPair(loaded, loss);
                Debug.WriteLine($"Event comparison read in {timer.ElapsedMilliseconds} ms");
            }

            if (pair is null)
            {
                throw new InvalidDataException();
            }

            _cachedPair = pair;
            PresentEventPair(loss, pair);
        }
        catch (Exception error)
        {
            if (!request.IsCancellationRequested)
            {
                Debug.WriteLine($"Event comparison: {error.GetType().Name} after {timer.ElapsedMilliseconds} ms");
                EventExplanation.Text = error switch
                {
                    ExpiredSelectionException => "Один из снимков уже недоступен. Вернитесь к событиям и обновите историю.",
                    OperationCanceledException => "Сравнение заняло больше 45 секунд. Выберите событие ещё раз.",
                    _ => "Снимки не удалось сравнить. Доступны только данные опросов диска."
                };
            }
        }
        finally
        {
            if (ReferenceEquals(_eventRead, request))
            {
                _eventRead = null;
                if (!_lifetime.IsCancellationRequested)
                {
                    EventProgress.Visibility = Visibility.Collapsed;
                }
            }
        }
    }

    private static bool Matches(EventPair? pair, Loss loss)
    {
        return pair is not null && pair.Before.Key == loss.BeforeKey && pair.After.Key == loss.AfterKey;
    }

    private static EventPair? ExtractPair(Dashboard data, Loss loss)
    {
        if (data.Comparison is not Comparison changes || data.Choices[data.Position].Key != loss.AfterKey)
        {
            return null;
        }

        var after = data.Choices[data.Position];
        var before = data.CompareKey is null ? data.Choices[data.Position + 1]
            : data.Choices.First(item => item.Key == data.CompareKey);
        if (before.Key != loss.BeforeKey || before.At > loss.Start || after.At < loss.MinimumAt ||
            (data.CompareKey is null && before.At < after.At - 86400))
        {
            return null;
        }

        // Обычный обзор может включать сутки, а пара снимков — только часть этого времени.
        int gaps = data.Points.Count(point => point.Gap && point.At > before.At);
        int events = data.Losses.Count(item => item.Start >= before.At && item.MinimumAt <= after.At);
        return new EventPair(before, after, changes, gaps, events, data.Quality);
    }

    private void PresentEventPair(Loss loss, EventPair pair)
    {
        Comparison changes = pair.Changes;
        EventPeriod.Text = $"Папки между снимками № {pair.Before.Number} и № {pair.After.Number}   ·   " +
            $"{Stamp(pair.Before.At)} — {Stamp(pair.After.At)}";
        var notes = new List<string>();
        if (loss.Recovered is double at && at <= pair.After.At)
        {
            notes.Add("Возврат места зафиксирован к завершению второго обхода. Временные файлы могли исчезнуть до замера.");
        }

        if (changes.ScanStart < loss.MinimumAt)
        {
            notes.Add("Второй обход начался до минимума. Часть папок могла быть измерена раньше.");
        }

        if (pair.Events > 1)
        {
            notes.Add($"Снижений за этот интервал — {pair.Events}. Разделить их вклад по снимкам нельзя.");
        }

        if (pair.Gaps > 0)
        {
            notes.Add($"Перерывов в опросах между снимками — {pair.Gaps}.");
        }

        notes.Add("Рост папок показан за весь интервал. Он не доказывает причину снижения.");
        EventExplanation.Text = string.Join(" ", notes);
        EventBalance.Text = $"Занято на диске {Delta(changes.Change)}\nРост папок {Delta(changes.Grown)}" +
            $"   ·   Уменьшение {Delta(-changes.Shrunk)}\nВне сравнимых папок {Delta(changes.Residual)}\n" +
            LocalizeSizes($"{pair.Quality} {changes.Links}".TrimEnd());
        EventAccuracy.Visibility = Visibility.Visible;
        SetFolders(changes.Items);
        MapNote.Text = changes.Items.Length == 0
            ? "Между этими снимками в сравнимых папках роста нет."
            : $"Наибольший прирост за интервал — {changes.Items[0].Name}  {Delta(changes.Items[0].Bytes)}";
        MapNote.Visibility = Visibility.Visible;
        DrawTiles();
    }

    private void ReturnToEvents(object sender, RoutedEventArgs args)
    {
        LeaveEvent();
        Heading.Text = EventsTab.Content.ToString();
        Title = $"WasteWatcher · {Heading.Text}";
        ShowPage();
        Scroller.UpdateLayout();
        Scroller.ChangeView(null, _eventsOffset, null, true);
    }

    private void LeaveEvent()
    {
        if (!_inEvent)
        {
            return;
        }

        _inEvent = false;
        _eventRead?.Cancel();
        _eventRead = null;
        EventProgress.Visibility = BackToEvents.Visibility = EventPanel.Visibility = Visibility.Collapsed;
        PickerBar.Visibility = Status.Visibility = MapNote.Visibility = Visibility.Visible;
        SetFolders(_data?.Comparison?.Items ?? []);
    }
}
