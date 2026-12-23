using System.Diagnostics;
using System.Security;
using Microsoft.UI.Xaml;
using Microsoft.Win32;

namespace WasteWatcher.Desktop;

internal static class ThemePreference
{
    // Настройка принадлежит пользователю Windows и не зависит от расположения истории.
    private const string Key = @"Software\WasteWatcher\Desktop";
    private const string Value = "Theme";

    public static ElementTheme Read()
    {
        try
        {
            using var key = Registry.CurrentUser.OpenSubKey(Key);
            return key?.GetValue(Value, null, RegistryValueOptions.DoNotExpandEnvironmentNames) switch
            {
                "Light" => ElementTheme.Light,
                "Dark" => ElementTheme.Dark,
                _ => ElementTheme.Default
            };
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or SecurityException)
        {
            Debug.WriteLine($"Theme read failed: {error.GetType().Name}");
            return ElementTheme.Default;
        }
    }

    public static bool Save(ElementTheme theme)
    {
        try
        {
            using var key = Registry.CurrentUser.CreateSubKey(Key);
            key.SetValue(Value, theme.ToString(), RegistryValueKind.String);
            return true;
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or SecurityException)
        {
            Debug.WriteLine($"Theme save failed: {error.GetType().Name}");
            return false;
        }
    }
}
