# Запуск из winui.test_window с отдельным хранилищем в tmp.
param([Parameter(Mandatory)][string]$Directory, [switch]$Trace, [switch]$PreviewBuild, [switch]$Theme, [switch]$Controls, [string]$OtherDrive)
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

function Select-WindowOption([string]$Id, [string]$Label) {
    Write-Output "Выбор $Id ($Label)"
    (Wait-WindowElement $Id).GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern).Expand()
    Start-Sleep -Milliseconds 400
    $items = Get-WindowElements | Where-Object {
        $_.Current.Name -eq $Label -and $_.Current.ControlType -eq [Windows.Automation.ControlType]::ListItem
    }
    $item = $items | Where-Object { !$_.Current.IsOffscreen -and $_.Current.IsEnabled } | Select-Object -Last 1
    if (!$item) { throw "В списке $Id отсутствует $Label" }
    $item.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Start-Sleep -Milliseconds 900
}

$process = Start-TestWindow
try {
    if ($OtherDrive) {
        $null = Wait-WindowElement CapacityLabel '*70,7 ГиБ*'
        Select-WindowOption DriveSelector "Диск ${OtherDrive}:"
        $null = Wait-WindowElement CapacityLabel '*41,0 ГиБ*'
        (Wait-WindowElement ObserverTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
        $null = Wait-WindowElement "DriveStatus$OtherDrive" '*№ 4*'
        Invoke-WindowButton "DriveHistory$OtherDrive"
        $null = Wait-WindowElement CapacityLabel '*41,0 ГиБ*'
        (Wait-WindowElement SettingsTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
        (Wait-WindowElement "WatchDrive$OtherDrive").GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern).Toggle()
        Invoke-WindowButton PrimaryButton
        Start-Sleep -Milliseconds 1200
        (Wait-WindowElement HomeTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
        $null = Wait-WindowElement CapacityLabel '*70,7 ГиБ*'
        Write-Output 'Проверены переключение истории, переход к снимку и отключение дополнительного диска.'
        return
    }
    if ($Controls) {
        $null = Wait-WindowElement Status '*нет снимков*'
        (Wait-WindowElement SettingsTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
        $null = Wait-WindowElement AreaHint '*Локальная папка'
        Select-WindowOption AreaChoice ("Диск " + [System.IO.Path]::GetPathRoot($directory).Substring(0, 2).ToUpperInvariant())
        Invoke-WindowButton CloseButton
        $null = Wait-WindowElement AreaHint '*Локальная папка'
        Select-WindowOption RateChoice '2 часа'
        Select-WindowOption SpeedChoice 'Щадящая'
        Select-WindowOption PlanChoice 'Подробный'
        $null = Wait-WindowElement StorageUsage '*448*'
        Write-Output 'Настройки изменены'
        (Wait-WindowElement ObserverTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
        $null = Wait-WindowElement WatchHint '*Локальная папка'
        Invoke-WindowButton CaptureButton
        $null = Wait-WindowElement ObserverMessage 'Снимок сохранён.'
        $null = Wait-WindowElement ScanHeading 'Полный обход*'
        $null = Wait-WindowElement ScanMemory 'Не использован'
        (Wait-WindowElement HomeTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
        $null = Wait-WindowElement PinButton 'Закрепить снимок*'
        Invoke-WindowButton PinButton
        $null = Wait-WindowElement PinButton 'Открепить снимок*'
        Invoke-WindowButton Refresh
        Start-Sleep -Milliseconds 400
        for ($i = 0; $i -lt 40 -and !(Wait-WindowElement PinButton).Current.IsEnabled; $i++) {
            Start-Sleep -Milliseconds 200
        }
        $null = Wait-WindowElement PinButton 'Открепить снимок*'
        Invoke-WindowButton PinButton
        Invoke-WindowButton PrimaryButton
        $null = Wait-WindowElement Status '*откреплён*'
        Write-Output 'Проверены закрепление, обновление истории и снятие закрепления.'
        (Wait-WindowElement ObserverTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
        Invoke-WindowButton WatchToggle
        $null = Wait-WindowElement WatchTitle 'Наблюдение активно'
        Invoke-WindowButton WatchToggle
        $null = Wait-WindowElement WatchTitle 'Наблюдение на паузе'
        Start-Sleep -Milliseconds 3300
        Invoke-WindowButton WatchToggle
        $null = Wait-WindowElement WatchTitle 'Наблюдение активно'
        Invoke-WindowButton StopButton
        Invoke-WindowButton PrimaryButton
        $null = Wait-WindowElement WatchTitle 'Наблюдение остановлено'
        Write-Output 'Проверены скорость, профиль, интервал, ручной обход, запуск, пауза, продолжение и остановка.'
        return
    }
    $null = Wait-WindowElement CapacityLabel '*70,7 ГиБ*'
    Write-Output "Обзор доступен через $($timer.ElapsedMilliseconds) мс"
    $null = Wait-WindowElement ChartNote '*— 1'
    Assert-PickerLayout
    $null = Wait-WindowElement PinButton 'Закрепить снимок № 3'
    Invoke-WindowButton QuickCompare
    $null = Wait-WindowElement PeriodDay '*20.12 13:00*'
    foreach ($id in 'PeriodHour','PeriodThreeDays','PeriodWeek','PeriodMonth') {
        if ((Wait-WindowElement $id).Current.IsEnabled) { throw "Для $id выбран слишком далёкий снимок" }
    }
    Invoke-WindowButton PeriodDay
    $null = Wait-WindowElement ChartNote '*20.12 13:00*21.12 16:00*'
    Invoke-WindowButton QuickCompare
    Invoke-WindowButton CustomPeriod
    $null = Wait-WindowElement HistoryTitle 'Начало периода'
    Select-OldestSnapshot
    Invoke-WindowButton QuickCompare
    Invoke-WindowButton DefaultPeriod
    $null = Wait-WindowElement ChartNote '*24 часов*'
    Write-Output 'Проверены быстрые периоды, отбор по времени и возврат к предыдущему снимку.'
    (Wait-WindowElement ObserverTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    $null = Wait-WindowElement WatchTitle 'Наблюдение остановлено'
    $null = Wait-WindowElement LastCapture '*№ 3'
    $null = Wait-WindowElement ScanHeading 'Инкрементальный обход*№ 3'
    $null = Wait-WindowElement ScanDuration '28,0 с'
    $null = Wait-WindowElement ScanCpu '18,0 с'
    $null = Wait-WindowElement ScanMemory '15,0 МиБ'
    $null = Wait-WindowElement ScanSavings '*87,5*'
    $null = Wait-WindowElement ScanReference '*№ 2*72,0*70,0*'
    $null = Wait-WindowElement AvailableMemory '*377,0 МиБ*нехватки памяти*'
    $null = Wait-WindowElement ProcessorFrequency '*8–100%*17%*низкой под нагрузкой*'
    if ((Wait-WindowElement StartupSwitch).Current.IsEnabled) { throw 'Изолированный запуск допускает изменение автозагрузки' }
    Invoke-WindowButton IntervalLink
    $null = Wait-WindowElement StorageUsage '*384*'
    foreach ($id in 'AreaChoice', 'RateChoice', 'SpeedChoice', 'PlanChoice', 'ThemeChoice') {
        $combo = (Wait-WindowElement $id).GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern)
        $combo.Expand()
        Start-Sleep -Milliseconds 350
        if ($combo.Current.ExpandCollapseState -ne 'Expanded') { throw "Список $id не раскрылся" }
        $combo.Collapse()
        Start-Sleep -Milliseconds 250
    }
    (Wait-WindowElement HomeTab).GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Write-Output 'Проверены наблюдатель, защита автозапуска, объём хранения и пять списков настроек.'
    Invoke-WindowButton ChartLoss1
    $null = Wait-WindowElement EventPeriod '*№ 2*№ 3*'
    Invoke-WindowButton BackToEvents
    $homeTab = Wait-WindowElement HomeTab
    $homeTab.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Invoke-WindowButton Investigate
    $null = Wait-WindowElement ReasonTitle 'Изменения по категориям'
    $null = Wait-WindowElement ReasonHint '*по расположению файлов*'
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
    $null = Wait-WindowElement EventVerdict 'Временное снижение*'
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
    $null = Wait-WindowElement EventVerdict '*несколько снижений*'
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
    $null = Wait-WindowElement BalanceWarning '*3,5 ГиБ*остаток скрыты*'
    if (Get-WindowElements | Where-Object { $_.Current.AutomationId -in 'Share','Remaining' }) {
        throw 'Для нестабильного снимка остался процент или остаток'
    }
    Invoke-WindowButton Refresh
    $null = Wait-WindowElement Accounted '*164,7 ГиБ*'
    $null = Wait-WindowElement Share '*%*'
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
    $null = Wait-WindowElement EventExplanation '*нет двух снимков*'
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
catch {
    Write-Output $_.ScriptStackTrace
    throw
}
finally {
    Close-TestWindow
}
