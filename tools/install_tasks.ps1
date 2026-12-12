<#
Регистрация локального запуска ai-newswire в Планировщике Windows.

  powershell -NoProfile -ExecutionPolicy Bypass -File tools\install_tasks.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\install_tasks.ps1 -EveryMinutes 20
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\install_tasks.ps1 -Remove

Задач две:
  ai-newswire-backend — бэкенд Freefield (нужен для генерации обложек), старт при входе в систему;
  ai-newswire-cycle   — цикл пайплайна каждые N минут.
#>
param(
    [switch]$Remove,
    [ValidateRange(5, 240)][int]$EveryMinutes = 30
)

$ErrorActionPreference = 'Stop'
$tools = $PSScriptRoot
$backend = Join-Path $tools 'start_backend.bat'
$cycle = Join-Path $tools 'run_cycle.bat'

function Remove-Tasks {
    foreach ($name in @('ai-newswire-cycle', 'ai-newswire-backend')) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "удалена задача $name"
        }
    }
    # запущенный бэкенд остаётся висеть в памяти — снимаем по имени окна задачи
    Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
        Where-Object { $_.CommandLine -like '*local_backend.py*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host "остановлен бэкенд pid $($_.ProcessId)" }
}

if ($Remove) { Remove-Tasks; exit 0 }

foreach ($path in @($backend, $cycle)) {
    if (-not (Test-Path $path)) { throw "нет файла $path" }
}

# Бэкенд: без окна консоли, не настраиваем на параллельные запуски — IgnoreNew.
$backendAction = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -Command `"& '$backend'`""
$backendTrigger = New-ScheduledTaskTrigger -AtLogOn
$backendSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
# В PS 5.1 у New-ScheduledTaskSettingsSet нет -MultipleInstancePolicy: ставим свойством CIM-объекта.
# 2 = IgnoreNew: новый запуск не стартует, пока живой предыдущий.
$backendSettings.MultipleInstances = 2
Register-ScheduledTask -TaskName 'ai-newswire-backend' -Action $backendAction `
    -Trigger $backendTrigger -Settings $backendSettings -Description 'ComfyUI + gateway для генерации обложек ai-newswire' -Force | Out-Null

# Цикл: раз в $EveryMinutes минут.
$cycleAction = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -Command `"& '$cycle'`""
$cycleTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$cycleSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 40)
$cycleSettings.MultipleInstances = 2
Register-ScheduledTask -TaskName 'ai-newswire-cycle' -Action $cycleAction `
    -Trigger $cycleTrigger -Settings $cycleSettings -Description "Цикл новостного пайплайна каждые $EveryMinutes минут" -Force | Out-Null

Write-Host "задачи зарегистрированы (цикл: каждые $EveryMinutes мин)"
Write-Host "снять: powershell -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath -Remove"
