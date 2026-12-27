using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    private bool _pinning;

    private static string PeriodLabel(double start, double end)
    {
        string format = Stamp(start, "yyyy") == Stamp(end, "yyyy") ? "dd.MM HH:mm" : "dd.MM.yyyy HH:mm";
        return $"{Stamp(start, format)} — {Stamp(end, format)}";
    }

    private void UpdatePin(SnapshotChoice snapshot)
    {
        string action = snapshot.Pinned ? "Открепить снимок" : "Закрепить снимок";
        PinIcon.Glyph = snapshot.Pinned ? "\uE77A" : "\uE718";
        PinIcon.Foreground = snapshot.Pinned ? ChangeIcon.Foreground : PickerLabel.Foreground;
        string label = $"{action} № {snapshot.Number}";
        AutomationProperties.SetName(PinButton, label);
        ToolTipService.SetToolTip(PinButton, snapshot.Pinned
            ? label : $"{label} · Сохранить при автоматическом прореживании");
    }

    private async void TogglePin(object sender, RoutedEventArgs args)
    {
        if (_pinning || _loading || _data is not Dashboard data)
        {
            return;
        }

        _pinning = true;
        PinButton.IsEnabled = Picker.IsEnabled = DriveSelector.IsEnabled = Refresh.IsEnabled = false;
        QuickCompare.IsEnabled = CompareButton.IsEnabled = ResetPeriod.IsEnabled = false;
        var snapshot = data.Choices[data.Position];
        try
        {
            if (snapshot.Pinned && !await ConfirmAsync($"Открепить снимок № {snapshot.Number}?",
                "К снимку снова будут применяться правила хранения. При следующем прореживании он может быть удалён.",
                "Открепить"))
            {
                return;
            }

            if (!ReferenceEquals(data, _data) || _lifetime.IsCancellationRequested)
            {
                return;
            }
            Status.Visibility = Visibility.Visible;
            Status.Text = "Сохраняем изменение…";
            var result = await PythonBridge.SetPinAsync(snapshot, data.Volume, _historyDrive, _lifetime.Token);
            if (!ReferenceEquals(data, _data) || _lifetime.IsCancellationRequested)
            {
                return;
            }
            if (result.Pin == "limit")
            {
                Status.Text = $"Недостаточно места для закрепления. Лимит на все диски — {Size(result.PinBudget)}.";
                return;
            }
            if (result.Pin != (snapshot.Pinned ? "unpinned" : "pinned"))
            {
                throw new InvalidDataException();
            }

            // Меняется только метка. Сравнение и распакованные данные заново не запрашиваем.
            var changed = snapshot with
            {
                Pinned = !snapshot.Pinned
            };
            data.Choices[data.Position] = changed;
            UpdatePin(changed);
            Status.Text = changed.Pinned ? $"Снимок № {snapshot.Number} закреплён и сохранится при прореживании."
                : $"Снимок № {snapshot.Number} откреплён.";
        }
        catch (ExpiredSelectionException)
        {
            Status.Text = "Снимок больше недоступен. Обновите список.";
        }
        catch (Exception error)
        {
            System.Diagnostics.Debug.WriteLine($"Pin failed: {error.GetType().Name}");
            if (!_lifetime.IsCancellationRequested)
            {
                Status.Text = "Не удалось подтвердить изменение. Обновите список и проверьте закрепление.";
            }
        }
        finally
        {
            _pinning = false;
            if (!_lifetime.IsCancellationRequested)
            {
                DriveSelector.IsEnabled = Refresh.IsEnabled = ResetPeriod.IsEnabled = true;
                PinButton.IsEnabled = Picker.IsEnabled = _data is not null;
                QuickCompare.IsEnabled = CompareButton.IsEnabled = _data?.Comparison is not null;
            }
        }
    }

    private void OpenPeriods(object sender, object args)
    {
        PeriodOptions.Children.Clear();
        if (_data is not Dashboard data)
        {
            return;
        }

        var end = data.Choices[data.Position];
        PeriodEnd.Text = $"Конец — № {end.Number} от {Stamp(end.At, "dd.MM.yyyy HH:mm")}. " +
            "Справа ближайшее доступное начало.";
        DefaultPeriod.Visibility = data.CompareKey is null ? Visibility.Collapsed : Visibility.Visible;
        var older = data.Choices.Skip(data.Position + 1).Where(item => item.At < end.At).ToArray();
        const int hour = 3600;
        const int day = 24 * hour;
        // Календарный месяц учитывает разную длину месяцев и местное время.
        var local = DateTimeOffset.FromUnixTimeSeconds((long)end.At).LocalDateTime;
        double month = new DateTimeOffset(local.AddMonths(-1)).ToUnixTimeSeconds();
        AddPeriod("Hour", "За час", end.At - hour, hour / 2);
        AddPeriod("Day", "За сутки", end.At - day, 6 * hour);
        AddPeriod("ThreeDays", "За 3 дня", end.At - 3 * day, day);
        AddPeriod("Week", "За неделю", end.At - 7 * day, day);
        AddPeriod("Month", "За месяц", month, day);

        void AddPeriod(string id, string title, double target, double tolerance)
        {
            // При равном расстоянии предпочтение более свежему снимку.
            var start = older.MinBy(choice => Math.Abs(choice.At - target));
            bool available = start is not null && Math.Abs(start.At - target) <= tolerance;
            string date = available ? Stamp(start!.At) : "Нет снимка";
            var content = new Grid();
            content.Children.Add(new TextBlock { Text = title });
            content.Children.Add(new TextBlock { Text = date, HorizontalAlignment = HorizontalAlignment.Right });
            var button = new Button
            {
                Content = content,
                Style = (Style)Application.Current.Resources["SubtleButtonStyle"],
                HorizontalAlignment = HorizontalAlignment.Stretch,
                HorizontalContentAlignment = HorizontalAlignment.Stretch,
                IsEnabled = available
            };
            AutomationProperties.SetAutomationId(button, "Period" + id);
            AutomationProperties.SetName(button, $"{title}  ·  {date}");
            if (available)
            {
                ToolTipService.SetToolTip(button, $"Снимок № {start!.Number} от {Stamp(start.At, "dd.MM.yyyy HH:mm:ss")}");
                button.Click += async (_, _) =>
                {
                    PeriodFlyout.Hide();
                    if (ReferenceEquals(data, _data))
                    {
                        await LoadAsync(end.Key, start.Key);
                    }
                };
            }
            PeriodOptions.Children.Add(button);
        }
    }

    private void SelectCustomPeriod(object sender, RoutedEventArgs args)
    {
        PeriodFlyout.Hide();
        if (!_loading && _data?.Comparison is not null)
        {
            _choosingStart = true;
            HistoryFlyout.ShowAt(QuickCompare);
        }
    }
}
