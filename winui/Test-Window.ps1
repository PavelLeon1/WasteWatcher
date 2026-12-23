# Запуск из winui.test_window с отдельным хранилищем в tmp.
param([Parameter(Mandatory)][string]$Directory, [switch]$Trace, [switch]$PreviewBuild, [switch]$Theme)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$exe = Join-Path $PSScriptRoot 'WasteWatcher.Desktop\bin\Release\net10.0-windows10.0.26100.0\win-x64\WasteWatcher.Desktop.exe'
if ($PreviewBuild) { $exe = $exe.Replace('\bin\Release\', '\bin\preview\x64\Release\') }
$directory = (Resolve-Path -LiteralPath $Directory).Path
$timer = [System.Diagnostics.Stopwatch]::StartNew()
function Start-TestWindow {
    Start-Process -FilePath $exe -PassThru -ArgumentList @('--directory', ('"' + $directory + '"'))
}

function Close-TestWindow {
    if (!$process.HasExited) {
        $null = $process.CloseMainWindow()
        if (!$process.WaitForExit(5000)) { throw 'Окно не закрылось' }
    }
}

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

$process = Start-TestWindow
try {
    $null = Wait-WindowElement CapacityLabel '*70,7 ГиБ*'
    Write-Output "Обзор доступен через $($timer.ElapsedMilliseconds) мс"
    $null = Wait-WindowElement ChartNote '*— 1'
    Assert-PickerLayout
    Invoke-WindowButton ChartLoss1
    $null = Wait-WindowElement EventPeriod '*№ 2*№ 3*'
    Invoke-WindowButton BackToEvents
    $homeTab = Wait-WindowElement HomeTab
    $homeTab.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Invoke-WindowButton Investigate
    $null = Wait-WindowElement FlowGrowth '*3,1 ГиБ*'
    $null = Wait-WindowElement FlowShrink '*1,6 ГиБ*'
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
    Invoke-WindowButton Growth1
    $null = Wait-WindowElement FolderDelta '+360,0 МиБ'
    Invoke-WindowButton Growth8
    $null = Wait-WindowElement FolderDelta '+1,2 ГиБ'
    $null = Wait-WindowElement FolderName 'Другие папки'
    Invoke-WindowButton Tile0
    $null = Wait-WindowElement FolderDelta '+850,0 МиБ'
    $window = [Windows.Automation.AutomationElement]::FromHandle($process.MainWindowHandle)
    $window.GetCurrentPattern([Windows.Automation.TransformPattern]::Pattern).Resize(775, 910)
    $tab = Wait-WindowElement CoverageTab
    $tab.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    $null = Wait-WindowElement Accounted '*164,7 ГиБ*'
    $null = Wait-WindowElement Share '*%*'
    if (Get-WindowElements | Where-Object { $_.Current.AutomationId -eq 'Status' }) {
        throw 'Осталась лишняя строка под заголовком'
    }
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
    $null = Wait-WindowElement Accounted '*163,1 ГиБ*'
    Invoke-WindowButton Refresh
    $null = Wait-WindowElement Accounted '*164,7 ГиБ*'
    Invoke-WindowButton Picker
    Select-OldestSnapshot
    $null = Wait-WindowElement Picker '*Снимок № 1 *'
    $null = Wait-WindowElement BalanceHeading '*недоступен*'
    if (Get-WindowElements | Where-Object { $_.Current.AutomationId -in 'Share','Remaining' }) {
        throw 'Для снимка без ёмкости остался процент или остаток'
    }
    $events = Wait-WindowElement EventsTab
    $events.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Invoke-WindowButton Episode0
    $null = Wait-WindowElement EventExplanation '*нет двух полных снимков*'
    if (Get-WindowElements | Where-Object { $_.Current.AutomationId -eq 'FolderDelta' }) {
        throw 'Остались данные другого события'
    }
    Invoke-WindowButton BackToEvents
    Write-Output 'Проверены детали снижения, возврат к периоду, карта, навигация, выбор дня, порядок и обновление.'
    if ($Theme) {
        $path = 'Software\WasteWatcher\Desktop'
        $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($path)
        $original = $key.GetValue('Theme', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        if ($null -ne $original -and $key.GetValueKind('Theme') -ne [Microsoft.Win32.RegistryValueKind]::String) {
            $key.Dispose()
            throw 'Настройка темы имеет нестандартный тип. Проверка остановлена до изменения.'
        }
        try {
            foreach ($i in 1..2) {
                $action = (Wait-WindowElement ThemeButton).Current.Name
                $selected, $expected = switch ($action) {
                    'Включить светлую тему' { 'Light', 'Включить тёмную тему' }
                    'Включить тёмную тему' { 'Dark', 'Включить светлую тему' }
                    default { throw 'Не удалось определить тему' }
                }
                Invoke-WindowButton ThemeButton
                $null = Wait-WindowElement ThemeButton $expected
                if ($key.GetValue('Theme') -ne $selected) { throw 'Выбор темы не сохранён' }
                Close-TestWindow
                $process = Start-TestWindow
                $null = Wait-WindowElement CapacityLabel '*70,7 ГиБ*'
                $null = Wait-WindowElement ThemeButton $expected
                Write-Output "Тема $selected восстановлена после перезапуска"
            }
        }
        finally {
            if ($null -eq $original) { $key.DeleteValue('Theme', $false) }
            else { $key.SetValue('Theme', $original) }
            $key.Dispose()
        }
    }
}
finally {
    Close-TestWindow
}
