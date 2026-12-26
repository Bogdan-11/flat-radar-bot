@echo off
chcp 65001 >nul
cd /d "%~dp0.."

echo ============================================================
echo   FlatRadar — Обновление и исправление установленного бота
echo ============================================================

if not exist ".venv\Scripts\python.exe" (
    echo [WARN] .venv не найден, запускаю первичную установку...
    call scripts\win11_setup.bat
    exit /b %errorlevel%
)

echo [1/4] Обновляю зависимости Python (если нужно)...
".venv\Scripts\python.exe" -m pip install --no-cache-dir -r requirements.txt

echo [2/4] Создаю бэкап БД, обновляю налог/критерии и пересчитываю скоринг...
".venv\Scripts\python.exe" -m bot.migrate_rescore

echo [3/4] Прогоняю автотесты ядра...
".venv\Scripts\python.exe" -m unittest discover -s tests -v

echo [4/4] Проверяю ВСЕ 9 площадок и Telegram...
".venv\Scripts\python.exe" -m bot.doctor
".venv\Scripts\python.exe" -m bot.test_provider all

echo.
echo [OK] Обновление завершено! Теперь запустите scripts\win11_run.bat
echo      и в Telegram нажмите /scan для сбора объявлений со всех сайтов.
pause
