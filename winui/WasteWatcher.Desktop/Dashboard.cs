namespace WasteWatcher.Desktop;

internal sealed record BridgeResponse(int Version, Dashboard? Data, DiskReport[]? Reports);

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
    AllocationRow[] Extras, WindowsReport? Windows);

internal sealed record AllocationRow(string Name, long Bytes);

internal sealed record WindowsReport(double At, bool Included, long? System, long? Ntfs, long? Directories,
    long? Streams, long? Shadow, long? ShadowUsed, long? Drift);

internal sealed record SnapshotChoice(string Key, double At, long Number)
{
    public DateTime Day => DateTimeOffset.FromUnixTimeSeconds((long)At).LocalDateTime.Date;

    public string Label => $"{Display.Stamp(At, "HH:mm:ss")}     ·     № {Number}";
}

internal sealed record Comparison(
    double Start, double ScanStart, long Change, long Grown, long Shrunk, long Residual,
    FolderGrowth[] Items, string Links);

internal sealed record FolderGrowth(string Name, string Path, long? Before, long? After, long Bytes);

internal sealed record PointSample(double At, long Free, bool Gap);

internal sealed record Loss(
    double Start, double Detected, double MinimumAt, long FreeBefore, long FreeLow,
    long Bytes, double? Recovered, string? BeforeKey, string? AfterKey);
