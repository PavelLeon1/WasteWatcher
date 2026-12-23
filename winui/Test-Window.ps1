# Запуск из winui.test_window с отдельным хранилищем в tmp.
param([Parameter(Mandatory)][string]$Directory, [switch]$Trace)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$exe = Join-Path $PSScriptRoot 'WasteWatcher.Desktop\bin\Release\net10.0-windows10.0.26100.0\win-x64\WasteWatcher.Desktop.exe'
$directory = (Resolve-Path -LiteralPath $Directory).Path
$timer = [System.Diagnostics.Stopwatch]::StartNew()
$process = Start-Process -FilePath $exe -PassThru -ArgumentList @('--directory', ('"' + $directory + '"'))

function Get-WindowElements {
    $process.Refresh()
    if ($process.HasExited) { throw "Окно закрылось с кодом $($process.ExitCode)" }
    if ($process.MainWindowHandle -eq 0) { return }
    $window = [Windows.Automation.AutomationElement]::FromHandle($process.MainWindowHandle)
    $window.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
}

function Wait-WindowElement([string]$Id, [string]$Label = '*') {
    for ($i = 0; $i -lt 80; $i++) {
        Start-Sleep -Milliseconds 200
        $found = Get-WindowElements | Where-Object {
            $_.Current.AutomationId -eq $Id -and $_.Current.Name -like $Label
        } | Select-Object -First 1
        if ($found) { return $found }
    }
    throw "Не найден элемент $Id с подписью $Label"
}

function Invoke-WindowButton([string]$Id) {
    $button = Wait-WindowElement $Id
    $button.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
}

function Assert-PickerLayout {
    $snapshot = (Wait-WindowElement Picker).Current.BoundingRectangle
    $refresh = (Wait-WindowElement Refresh).Current.BoundingRectangle
    if ($snapshot.Top -ne $refresh.Top -or $snapshot.Height -ne $refresh.Height) {
        throw 'Высота или положение кнопок не совпадают'
    }
}

function Invoke-Snapshot([string]$Time) {
    $row = Get-WindowElements | Where-Object {
        $_.Current.Name -like $Time -and $_.Current.ControlType -eq [Windows.Automation.ControlType]::ListItem
    } | Select-Object -First 1
    $row.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
}

function Select-OldestSnapshot {
    $days = Wait-WindowElement HistoryDay
    $days.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern).Expand()
    Start-Sleep -Milliseconds 400
    $firstDay = Get-WindowElements | Where-Object {
        $_.Current.Name -like '*20 декабря 2026*' -and $_.Current.ControlType -eq [Windows.Automation.ControlType]::ListItem
    } | Select-Object -First 1
    $firstDay.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Start-Sleep -Milliseconds 400
    Invoke-Snapshot '13:00*№ 1'
}

try {
    $null = Wait-WindowElement CapacityLabel '*70,7 ГиБ*'
    Write-Output "Обзор доступен через $($timer.ElapsedMilliseconds) мс"
    $null = Wait-WindowElement ChartNote '*— 1'
    Assert-PickerLayout
    Invoke-WindowButton Investigate
    $null = Wait-WindowElement FlowLabel '*1,7 ГиБ*100,0 МиБ*'
    $null = Wait-WindowElement TraceButton 'Начать замер'
    if ($Trace) {
        Invoke-WindowButton TraceButton
        $null = Wait-WindowElement TraceStatus 'Наблюдаем*'
        Write-Output 'TRACE_BEGIN'
        Start-Sleep -Seconds 14
        Invoke-WindowButton TraceButton
        $null = Wait-WindowElement TraceStatus '*сохранён*'
        $null = Wait-WindowElement TraceRow0 '*python*576,0 МиБ*'
        Invoke-WindowButton Refresh
        $null = Wait-WindowElement TraceRow0 '*python*576,0 МиБ*'
        Write-Output 'Проверены запуск, остановка и повторное чтение диагностики.'
    }
    Invoke-WindowButton Episode1
    $null = Wait-WindowElement EventPeriod '*№ 2*№ 3*'
    $null = Wait-WindowElement EventTimes '*Минимум*'
    $null = Wait-WindowElement EventRecovery '*не менее 90*'
    $null = Wait-WindowElement EventTrace '*DemoWriter*'
    $null = Wait-WindowElement EventExplanation '*временные файлы*'
    $null = Wait-WindowElement FolderDelta '+850,0 МиБ'
    Invoke-WindowButton BackToEvents
    $null = Wait-WindowElement Interval '*21.12 13:00*21.12 16:00*'
    Invoke-WindowButton CompareButton
    $null = Wait-WindowElement HistoryTitle 'Начало периода'
    Select-OldestSnapshot
    $null = Wait-WindowElement Interval '*20.12 13:00*21.12 16:00*'
    $null = Wait-WindowElement LossHeading '*выбранный период*'
    Invoke-WindowButton Episode0
    $null = Wait-WindowElement EventPeriod '*№ 2*№ 3*'
    $null = Wait-WindowElement EventRecovery '*не зафиксирован*'
    if (Get-WindowElements | Where-Object { $_.Current.AutomationId -eq 'EventTrace' }) {
        throw 'Осталась диагностика другого события'
    }
    $null = Wait-WindowElement EventExplanation '*Снижений за этот интервал — 2*'
    $null = Wait-WindowElement FolderDelta '+850,0 МиБ'
    Invoke-WindowButton BackToEvents
    $null = Wait-WindowElement Interval '*20.12 13:00*21.12 16:00*'
    Invoke-WindowButton ResetPeriod
    $null = Wait-WindowElement Interval '*21.12 13:00*21.12 16:00*'
    Invoke-WindowButton ToMap
    $null = Wait-WindowElement FolderDelta '+850,0 МиБ'
    $window = [Windows.Automation.AutomationElement]::FromHandle($process.MainWindowHandle)
    $window.GetCurrentPattern([Windows.Automation.TransformPattern]::Pattern).Resize(775, 910)
    $tab = Wait-WindowElement CoverageTab
    $tab.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    $null = Wait-WindowElement BalanceHeading '*164,7 ГиБ*'
    Assert-PickerLayout
    Invoke-WindowButton Picker
    $null = Wait-WindowElement DayCount '*2'
    Invoke-WindowButton SortTimes
    $null = Wait-WindowElement SortTimes 'Сначала ранние*'
    $ordered = Get-WindowElements | Where-Object {
        $_.Current.Name -like '*:00:00*№*' -and $_.Current.ControlType -eq [Windows.Automation.ControlType]::ListItem
    }
    if ($ordered[0].Current.Name -notlike '13:00*№ 2') { throw 'Порядок снимков не изменился' }
    Invoke-Snapshot '13:00*№ 2'
    $null = Wait-WindowElement BalanceHeading '*163,1 ГиБ*'
    Invoke-WindowButton Refresh
    $null = Wait-WindowElement BalanceHeading '*164,7 ГиБ*'
    Invoke-WindowButton Picker
    Select-OldestSnapshot
    $null = Wait-WindowElement Status 'Снимок № 1 *'
    $events = Wait-WindowElement EventsTab
    $events.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Invoke-WindowButton Episode0
    $null = Wait-WindowElement EventExplanation '*нет двух полных снимков*'
    if (Get-WindowElements | Where-Object { $_.Current.AutomationId -eq 'FolderDelta' }) {
        throw 'Остались данные другого события'
    }
    Invoke-WindowButton BackToEvents
    Write-Output 'Проверены детали снижения, возврат к периоду, карта, навигация, выбор дня, порядок и обновление.'
}
finally {
    if (!$process.HasExited) {
        $null = $process.CloseMainWindow()
        if (!$process.WaitForExit(5000)) { throw 'Окно не закрылось' }
    }
}
