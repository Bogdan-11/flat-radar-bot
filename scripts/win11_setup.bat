@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0.."

echo ============================================
echo   FlatRadar — Установка на Windows 11
echo ============================================

set "PY_CMD="
where py >nul 2>&1 && (
    py -3.12 --version >nul 2>&1 && set "PY_CMD=py -3.12"
    if not defined PY_CMD py -3.11 --version >nul 2>&1 && set "PY_CMD=py -3.11"
    if not defined PY_CMD py -3 --version >nul 2>&1 && set "PY_CMD=py -3"
)
if not defined PY_CMD (
    where python >nul 2>&1 && set "PY_CMD=python"
)

if not defined PY_CMD (
    echo [ERROR] Python 3.11+ не найден!
    echo Скачайте Python с https://www.python.org/downloads/
    echo и при установке обязательно отметьте галочку "Add python.exe to PATH".
    pause
    exit /b 1
)

echo Найден интерпретатор: %PY_CMD%
%PY_CMD% --version

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [OK] Создан файл .env из шаблона .env.example
)
if not exist "config.yaml" (
    copy "config.example.yaml" "config.yaml" >nul
    echo [OK] Создан файл config.yaml из шаблона config.example.yaml
)

if not exist ".venv\Scripts\python.exe" (
    echo Создаю виртуальное окружение .venv...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Не удалось создать .venv
        pause
        exit /b 1
    )
)

echo Устанавливаю лёгкие зависимости из requirements.txt...
".venv\Scripts\python.exe" -m pip install --upgrade pip --no-cache-dir
".venv\Scripts\python.exe" -m pip install --no-cache-dir -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Ошибка установки зависимостей. Проверьте интернет и версию Python (3.11+).
    pause
    exit /b 1
)

echo.
echo [OK] Установка завершена!
echo Теперь откройте файл .env в Блокноте и впишите BOT_TOKEN и ALLOWED_USER_IDS.
echo После этого запустите scripts\win11_doctor.bat для проверки, а затем scripts\win11_run.bat.
pause
