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
}
