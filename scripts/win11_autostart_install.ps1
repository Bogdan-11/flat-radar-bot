# Устанавливает фоновый автозапуск FlatRadar в Планировщике заданий Windows 11
# Запуск (ПКМ -> Выполнить с помощью PowerShell, или из терминала):
# powershell -ExecutionPolicy Bypass -File .\scripts\win11_autostart_install.ps1

$ErrorActionPreference = "Stop"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonW = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
$TaskName = "FlatRadarBot"

if (-not (Test-Path $PythonW)) {
    Write-Error "Не найден $PythonW. Сначала запустите scripts\win11_setup.bat"
    exit 1
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "-O -B -m bot" `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 5 `
    -RestartInterval (New-TimeSpan -Minutes 2) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "FlatRadar Ultra-Light Telegram Apartment Monitor Bot" `
    -Force | Out-Null

Write-Host "[OK] Задача '$TaskName' создана в Планировщике заданий Windows 11!" -ForegroundColor Green
Write-Host "Бот будет автоматически запускаться в фоне (без чёрного окна) при входе в Windows."
Write-Host "Логи пишутся в: $ProjectDir\data\bot.log"
Write-Host "Чтобы запустить прямо сейчас, выполните: Start-ScheduledTask -TaskName $TaskName"
