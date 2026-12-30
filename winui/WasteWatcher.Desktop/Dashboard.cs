namespace WasteWatcher.Desktop;

internal sealed record BridgeResponse(int Version, Dashboard? Data, DiskReport[]? Reports, ObserverInfo? Observer,
    string? Pin, long PinBudget);

internal sealed record ObserverInfo(string Target, bool Available, bool Running, bool Fresh, double? Beat,
    string Note, bool Legacy, bool Paused, double? Started, bool Login, string Startup, int Interval,
    string Profile, bool Alerts, long? Loss, long Used, int Count, long Budget, int Days, long Database,
    RecentSnapshot[] Recent, DriveStatus[] Drives, string Speed = "auto",
    int PinnedCount = 0, long PinnedBytes = 0, long PinBudget = 0);

internal sealed record DriveStatus(string Target, bool Available, string Note, long? Free, double? SampleAt,
    long? Loss, RecentSnapshot[] Recent);

internal sealed record RecentSnapshot(long Number, double At, ScanStats? Stats = null);

internal sealed record ScanStats(long ElapsedMs, long CpuMs, long Measured, long Reused, long ReusedDirs,
    long CacheBytes, ScanBaseline? Baseline, ScanResources? Resources = null)
{
    public string Kind => ReusedDirs > 0 ? "Инкрементальный" : "Полный";
}

internal sealed record ScanBaseline(long Number, long ElapsedMs, long CpuMs);

internal sealed record ScanResources(int? AvailableMiB, int MemoryLimited, int? MinFrequency,
    int? MaxFrequency, int? BusyFrequency, int LowBusyStreak);

internal sealed record DiskReport(string Drive, string Volume, double Start, double Low, long Drop,
    long Recovered, long Lost, long Skipped, long Missed, DiskCandidate[] Candidates);

internal sealed record DiskCandidate(string Name, long Growth);

internal sealed record Dashboard(
    string Area,
    bool IsVolume,
    string Volume,
    bool CanTrace,
    DiskReport[]? Reports,
    bool Active,
    SnapshotChoice[] Choices,
    int Position,
    string? CompareKey,
    double At,
    long? Capacity,
    long Free,
    long Accounted,
    long Remainder,
    string Summary,
    string Quality,
    bool Extended,
    CoverageData Coverage,
    string Details,
    Comparison? Comparison,
    PointSample[] Points,
    Loss[] Losses,
    int Gaps);

internal sealed record CoverageData(long Measured, long WindowsApps, int Skipped, bool Excluded,
    AllocationRow[] Extras, WindowsReport? Windows, string Warning = "");

internal sealed record AllocationRow(string Name, long Bytes);

internal sealed record WindowsReport(double At, bool Included, long? System, long? Ntfs, long? Directories,
    long? Streams, long? Shadow, long? ShadowUsed, long? Drift);

internal sealed record SnapshotChoice(string Key, double At, long Number, bool Pinned)
{
    public DateTime Day => DateTimeOffset.FromUnixTimeSeconds((long)At).LocalDateTime.Date;

    public string Label => $"{Display.Stamp(At, "HH:mm:ss")}     ·     № {Number}" + (Pinned ? "   ·   Закреплён" : "");
}

internal sealed record Comparison(
    double Start, double ScanStart, long Change, long Grown, long Shrunk, long Residual,
    FolderGrowth[] Items, string Links, ChangeBreakdown Breakdown);

internal sealed record ChangeBreakdown(bool Volume, long FreeLoss, long? CapacityDelta, long Net,
    long? Outside, bool Estimates, bool Partial, AllocationRow[] Groups);

internal sealed record FolderGrowth(string Name, string Path, long? Before, long? After, long Bytes);

internal sealed record PointSample(double At, long Free, bool Gap);

internal sealed record Loss(
    double Start, double Detected, double MinimumAt, long FreeBefore, long FreeLow,
    long Bytes, double? Recovered, long? ReturnedBytes, string? BeforeKey, string? AfterKey);
