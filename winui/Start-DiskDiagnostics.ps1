# Одноразовый сеанс. Права запрашивает только отдельный сборщик событий.
[CmdletBinding()]
param(
    [ValidatePattern('^[A-Za-z]$')][string]$Drive = 'C',
    [ValidateRange(10, 14400)][int]$Seconds = 900
)

$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot 'WasteWatcher.Diagnostics\bin\Release\net10.0-windows\win-x64\WasteWatcher.Diagnostics.exe'
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) {
    throw 'Сначала соберите решение WasteWatcher.slnx в режиме Release x64.'
}

function Format-DiskAmount([long]$Bytes) {
    return ('{0:N2} МиБ' -f ($Bytes / 1MB))
}

Write-Host "Диск $Drive · длительность до $Seconds с · для остановки нажмите Ctrl+C"
$report = $null
& $exe --drive $Drive --seconds $Seconds --elevate | ForEach-Object {
    $message = $_ | ConvertFrom-Json
    if ($message.state -eq 'ready') {
        Write-Host 'Сбор начался. Воспроизведите изменение занятого места.'
    } else {
        $report = $message
    }
}
if ($LASTEXITCODE -ne 0 -or $report.version -ne 1) {
    throw "Сводка недоступна. Код завершения $LASTEXITCODE. $($report.error)"
}

Write-Host "Наибольшее снижение за интервал до 5 минут — $(Format-DiskAmount $report.biggestDrop)"
Write-Host "От начала замера прошло от $($report.from) до $($report.to) с. Вернулось до $(Format-DiskAmount $report.recovered)."
if ($report.candidates.Count -gt 0) {
    Write-Host 'Возможные участники снижения. Временное совпадение не доказывает причину.'
    $report.candidates | ForEach-Object {
        [pscustomobject]@{
            'Процесс' = $_.process.image
            'PID' = $_.process.pid
            'Наблюдаемый рост' = Format-DiskAmount $_.growth
        }
    } | Format-Table -AutoSize
} else {
    Write-Host 'В этом интервале не удалось связать прирост с процессами.'
}

Write-Host 'Активность за последние 15 минут замера. Пики разных процессов могут не совпадать во времени.'
$report.writers | ForEach-Object {
    [pscustomobject]@{
        'Процесс' = $_.image
        'PID' = $_.pid
        'Запросы записи' = Format-DiskAmount $_.requestedBytes
        'Пик роста' = Format-DiskAmount $_.peakObservedGrowth
        'Уменьшение' = Format-DiskAmount $_.observedDecrease
        'Вне наблюдения' = Format-DiskAmount $_.noLongerVisible
    }
} | Format-Table -AutoSize
Write-Host "Потери ETW $($report.lost) · пропуски по лимитам $($report.skipped) · недоступные замеры $($report.missed)"
Write-Host "События с неизвестным путём на всех дисках $($report.unmapped) · ошибки разбора $($report.invalid)"
Write-Host "Сборщик · CPU $($report.cpuPercent) % · пик памяти $(Format-DiskAmount $report.peakWorkingSet)"
