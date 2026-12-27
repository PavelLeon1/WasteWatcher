using System.Globalization;
using System.Text.RegularExpressions;

namespace WasteWatcher.Desktop;

internal static partial class Display
{
    private static readonly CultureInfo _culture = CultureInfo.GetCultureInfo("ru-RU");

    public static string Stamp(double seconds, string format = "dd.MM HH:mm")
    {
        return DateTimeOffset.FromUnixTimeSeconds((long)seconds).ToLocalTime().ToString(format, _culture);
    }

    // В пояснениях ядра есть даты с точками. Меняем только десятичные доли размеров и процентов.
    [GeneratedRegex(@"(?<=\d)\.(?=\d+ (?:[КМГТП]иБ|%))")]
    private static partial Regex DecimalSeparator();

    public static string LocalizeSizes(string text)
    {
        return DecimalSeparator().Replace(text, ",");
    }

    public static string Size(long bytes)
    {
        if (bytes < 1024)
        {
            return $"{bytes} Б";
        }

        string[] units = ["КиБ", "МиБ", "ГиБ", "ТиБ", "ПиБ"];
        double value = bytes;
        int index = -1;
        do
        {
            value /= 1024;
            index++;
        }
        while (value >= 1024 && index < units.Length - 1);

        return value.ToString("F1", _culture) + " " + units[index];
    }

    public static string Delta(long change)
    {
        string sign = change < 0 ? "−" : change > 0 ? "+" : "";
        return sign + Size(Math.Abs(change));
    }

    public static string ScanTime(long milliseconds)
    {
        if (milliseconds < 100)
        {
            return milliseconds == 0 ? "< 1 мс" : $"{milliseconds} мс";
        }

        if (milliseconds < 59950)
        {
            return (milliseconds / 1000d).ToString("F1", _culture) + " с";
        }

        long seconds = (milliseconds + 500) / 1000;
        return $"{seconds / 60} мин {seconds % 60:00} с";
    }

    public static string SavedReads(ScanStats stats)
    {
        if (stats.Reused == 0)
        {
            return "Запросов к файлам  ·  " + stats.Measured.ToString("N0", _culture);
        }

        string percent = ((double)stats.Reused / (stats.Measured + stats.Reused)).ToString("P1", _culture);
        return $"Кэш сэкономил {percent} обращений к файлам";
    }

    public static string ScanDifference(long current, long prior)
    {
        if (current == prior || prior <= 0)
        {
            return current == prior ? "без изменений" : "нет сравнения";
        }

        string direction = current < prior ? "меньше" : "больше";
        string percent = (Math.Abs((double)current - prior) / prior).ToString("P1", _culture);
        return $"на {percent} {direction}";
    }
}
