using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using static WasteWatcher.Desktop.Display;

namespace WasteWatcher.Desktop;

public sealed partial class MainWindow
{
    private static string MainFinding(Comparison pair)
    {
        ChangeBreakdown detail = pair.Breakdown;
        if (!detail.Volume)
        {
            return $"В выбранной папке {Delta(detail.Net)}. Свободное место измеряется на всём диске.";
        }

        if (detail.CapacityDelta is long capacity && capacity != 0)
        {
            return $"Ёмкость диска {Delta(capacity)}  ·  Занято {Delta(pair.Change)}";
        }

        if (detail.FreeLoss == 0)
        {
            return detail.Groups.Length == 0 ? "Изменений в сравнимых папках нет."
                : "Отдельные папки изменились. Общий объём свободного места остался прежним.";
        }

        if (detail.CapacityDelta is null)
        {
            return "Для проверки изменения ёмкости диска недостаточно данных.";
        }

        bool growth = pair.Change > 0;
        AllocationRow? first = detail.Groups.FirstOrDefault();
        if (detail.Outside is long unknown && Math.Sign(unknown) == Math.Sign(pair.Change) &&
            (first is null || Math.Abs(unknown) >= Math.Abs(first.Bytes)))
        {
            return $"Не удалось распределить по категориям  ·  {Delta(unknown)}";
        }

        if (first is null || Math.Sign(first.Bytes) != Math.Sign(pair.Change))
        {
            return "По снимкам не удалось выделить основную категорию.";
        }

        if (first.Name == "Прочие папки")
        {
            return $"Папки без известной категории  ·  {Delta(first.Bytes)}";
        }

        return $"{(growth ? "Наибольший прирост" : "Наибольшее сокращение")} среди измеренных категорий — {first.Name}  {Delta(first.Bytes)}";
    }

    private void AddReason(string name, long amount)
    {
        var row = RowGrid();
        Put(row, new FontIcon
        {
            Glyph = amount > 0 ? "\uE74B" : "\uE74A",
            FontSize = 13,
            Foreground = amount > 0 ? ChangeIcon.Foreground : ChartNote.Foreground
        }, 0);
        Put(row, Note(name), 1);
        Put(row, Note(Delta(amount)), 2);
        ReasonRows.Children.Add(row);
    }

    private void PresentReasons(Comparison pair)
    {
        ChangeBreakdown detail = pair.Breakdown;
        Leader.Text = MainFinding(pair);
        ReasonTitle.Text = detail.Volume ? "Изменения по категориям" : "Изменения в выбранной папке";
        // Внутри каждой группы рост и сокращение уже зачтены. Остальные строки тоже дают чистую сумму.
        var groups = detail.Groups.OrderByDescending(row => Math.Abs(row.Bytes)).Take(3).ToArray();
        foreach (var group in groups)
        {
            AddReason(group.Name, group.Bytes);
        }

        long rest = detail.Net - groups.Sum(group => group.Bytes);
        if (rest != 0)
        {
            AddReason("Остальные категории суммарно", rest);
        }

        if (detail.Outside is long outside && outside != 0)
        {
            AddReason(detail.Estimates ? "Остаток после учёта системных данных" : "Вне сравнимых папок", outside);
        }

        if (ReasonRows.Children.Count == 0)
        {
            ReasonRows.Children.Add(Note("Итоги по категориям не изменились."));
        }

        var notes = new List<string>();
        if (detail.CapacityDelta is long capacity && capacity != 0)
        {
            notes.Add($"Ёмкость диска изменилась на {Delta(capacity)}.");
        }

        if (!detail.Volume)
        {
            notes.Add("Здесь видна только часть диска.");
        }
        else if (detail.CapacityDelta is null)
        {
            notes.Add("Недостаточно данных о ёмкости диска.");
        }

        notes.Add("Категории определены по расположению файлов. Внутри каждой учтены и рост, и сокращение.");
        if (detail.Estimates)
        {
            notes.Add("В разбивку включены оценки системных данных из суммы вне сравнимых папок.");
        }

        if (detail.Partial)
        {
            notes.Add("Есть пропуски в обходе.");
        }

        ReasonHint.Text = string.Join(" ", notes);
    }

    private static string RecoveryText(Loss loss)
    {
        if (loss.Recovered is not double at || loss.ReturnedBytes is not long returned)
        {
            return "В доступных опросах быстрый возврат 90 % места не зафиксирован.";
        }

        string elapsed = ScanTime((long)Math.Round((at - loss.MinimumAt) * 1000));
        return $"За {elapsed} после минимума вернулось {Size(returned)} из {Size(loss.Bytes)} (не менее 90 %).";
    }

    private static string ExplainEvent(Loss loss, EventPair pair)
    {
        Comparison changes = pair.Changes;
        ChangeBreakdown detail = changes.Breakdown;
        if (detail.CapacityDelta is long capacity && capacity != 0)
        {
            return "За этот период изменилась и ёмкость диска";
        }

        if (loss.Recovered.HasValue)
        {
            return "Временное снижение свободного места";
        }

        if (!detail.Volume)
        {
            return "По одной папке нельзя объяснить снижение на всём диске";
        }

        if (pair.Events > 1)
        {
            return "На один интервал снимков пришлось несколько снижений";
        }

        if (pair.Gaps > 0 || changes.ScanStart < loss.MinimumAt || detail.CapacityDelta is null)
        {
            return "Не хватает данных для связи снижения с конкретной папкой";
        }

        if (changes.Change <= 0)
        {
            return "Между снимками итогового роста занятого места нет";
        }

        // Изменения подтверждены лишь на границах интервала, без вывода о виновном процессе.
        return MainFinding(changes);
    }
}
