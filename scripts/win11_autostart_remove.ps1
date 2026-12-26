# Удаляет задачу автозапуска FlatRadar из Планировщика заданий Windows 11
$TaskName = "FlatRadarBot"
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[OK] Задача '$TaskName' остановлена и удалена." -ForegroundColor Yellow
} else {
    Write-Host "Задача '$TaskName' не найдена."
}
