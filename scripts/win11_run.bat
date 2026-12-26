@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Сначала запустите scripts\win11_setup.bat
    pause
    exit /b 1
)

set PYTHONOPTIMIZE=1
set PYTHONDONTWRITEBYTECODE=1
set PYTHONUNBUFFERED=1

echo Запускаю FlatRadar (остановка: Ctrl+C)...
".venv\Scripts\python.exe" -m bot
pause
