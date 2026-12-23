using System.Runtime.InteropServices;
using System.Text;

namespace WasteWatcher.Diagnostics;

internal readonly record struct Allocation(Guid Id, long Bytes);

internal sealed class Volume
{
    private readonly string _prefix;
    private readonly string _root;

    public Volume(char drive)
    {
        _root = drive + @":\";
        var disk = new DriveInfo(_root);
        var name = new StringBuilder(512);
        if (disk.DriveType != DriveType.Fixed || disk.DriveFormat != "NTFS" ||
            QueryDosDeviceW(_root[..2], name, name.Capacity) == 0)
        {
            throw new NotSupportedException();
        }

        string device = name.ToString();
        const string prefix = @"\Device\HarddiskVolume";
        if (!device.StartsWith(prefix, StringComparison.OrdinalIgnoreCase) ||
            !uint.TryParse(device.AsSpan(prefix.Length), out _))
        {
            throw new NotSupportedException();
        }

        _prefix = device + "\\";
    }

    public long Free()
    {
        var current = new StringBuilder(512);
        if (QueryDosDeviceW(_root[..2], current, current.Capacity) == 0 ||
            !string.Equals(current + "\\", _prefix, StringComparison.OrdinalIgnoreCase) ||
            !GetDiskFreeSpaceExW(_root, 0, 0, out long free))
        {
            throw new IOException();
        }

        return free;
    }

    public bool Accepts(string path)
    {
        if (path.Length <= _prefix.Length || path.Length > 1024 ||
            !path.StartsWith(_prefix, StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        ReadOnlySpan<char> tail = path.AsSpan(_prefix.Length);
        return tail.IndexOfAny(':', '/', '\0') < 0 && !tail.Contains(@"\\", StringComparison.Ordinal) &&
            !path.Contains(@"\..\", StringComparison.Ordinal) && !path.Contains(@"\.\", StringComparison.Ordinal) &&
            !path.EndsWith(@"\..", StringComparison.Ordinal) && !path.EndsWith(@"\.", StringComparison.Ordinal);
    }

    internal string DevicePrefix => _prefix;

    // Открываем только существующий локальный файл для чтения атрибутов.
    // OBJ_DONT_REPARSE исключает перенаправление при разрешении имени.
    internal readonly Dictionary<string, int> Failures = [];

    private Allocation? Miss(string reason)
    {
        if (Failures.Count >= 16 && !Failures.ContainsKey(reason))
        {
            reason = "other";
        }

        Failures[reason] = Failures.GetValueOrDefault(reason) + 1;
        return null;
    }

    public unsafe Allocation? Measure(string path)
    {
        if (!Accepts(path))
        {
            return null;
        }

        fixed (char* text = path)
        {
            ushort length = checked((ushort)(path.Length * 2));
            var name = new UnicodeString { Length = length, Capacity = length, Buffer = text };
            var attributes = new ObjectAttributes
            {
                Length = sizeof(ObjectAttributes),
                Name = &name,
                Flags = 0x1040
            };

            // FILE_READ_ATTRIBUTES, общий доступ для чтения/записи/удаления, FILE_OPEN,
            // FILE_OPEN_REPARSE_POINT | FILE_OPEN_NO_RECALL | FILE_NON_DIRECTORY_FILE.
            const uint openReparsePoint = 0x00200000;
            const uint openNoRecall = 0x00400000;
            const uint nonDirectoryFile = 0x40;
            int status = NtCreateFile(out nint handle, 0x80, ref attributes, out _, 0, 0, 7, 1,
                openReparsePoint | openNoRecall | nonDirectoryFile, 0, 0);
            if (status < 0)
            {
                return Miss($"open_{status:X8}");
            }

            try
            {
                FileTag tag = default;
                StandardInfo info;
                FileIdentity identity;
                if (!GetFileInformationByHandleEx(handle, 9, &tag, sizeof(FileTag)) ||
                    (tag.Flags & (0x10 | 0x400 | 0x1000 | 0x40000 | 0x400000)) != 0 ||
                    !GetFileInformationByHandleEx(handle, 1, &info, sizeof(StandardInfo)) ||
                    !GetFileInformationByHandleEx(handle, 18, &identity, sizeof(FileIdentity)) ||
                    identity.Id == Guid.Empty || info.DeletePending != 0)
                {
                    return Miss("attributes_or_excluded");
                }

                long bytes = info.Allocated;
                if ((tag.Flags & (0x200 | 0x800)) != 0)
                {
                    Compression compressed;
                    if (!GetFileInformationByHandleEx(handle, 8, &compressed, sizeof(Compression)))
                    {
                        return Miss("compression");
                    }

                    bytes = compressed.Bytes;
                }

                return bytes >= 0 ? new Allocation(identity.Id, bytes) : null;
            }
            finally
            {
                CloseHandle(handle);
            }
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private unsafe struct UnicodeString
    {
        public ushort Length;
        public ushort Capacity;
        public char* Buffer;
    }

    [StructLayout(LayoutKind.Sequential)]
    private unsafe struct ObjectAttributes
    {
        public int Length;
        public nint Root;
        public UnicodeString* Name;
        public int Flags;
        public nint Descriptor;
        public nint Quality;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileIdentity
    {
        public long Volume;
        public Guid Id;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct StandardInfo
    {
        public long Allocated;
        public long Length;
        public uint Links;
        public byte DeletePending;
        public byte Directory;
    }

    [StructLayout(LayoutKind.Sequential, Size = 16)]
    private struct Compression
    {
        public long Bytes;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileTag
    {
        public uint Flags;
        public uint Tag;
    }

    [DllImport("ntdll.dll")]
    private static extern int NtCreateFile(out nint handle, uint access, ref ObjectAttributes attributes,
        out Guid ioStatus, nint size, uint flags, uint share, uint disposition, uint options, nint ea, uint eaLength);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern unsafe bool GetFileInformationByHandleEx(nint handle, int type, void* data, int length);

    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(nint handle);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int QueryDosDeviceW(string device, StringBuilder name, int length);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern bool GetDiskFreeSpaceExW(string root, nint available, nint total, out long free);
}
