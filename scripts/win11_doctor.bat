@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Сначала запустите scripts\win11_setup.bat
    pause
    exit /b 1
)

echo === 1. Автотесты ядра ===
".venv\Scripts\python.exe" -m unittest discover -s tests -v
echo.
echo === 2. Самодиагностика окружения, Telegram и курсов ===
".venv\Scripts\python.exe" -m bot.doctor
echo.
echo === 3. Тест площадок (Kufar и Onliner) ===
".venv\Scripts\python.exe" -m bot.test_provider by.kufar
".venv\Scripts\python.exe" -m bot.test_provider by.onliner
echo.
pause
