# FlatRadar — Ультралёгкий Telegram-бот для поиска квартир (Windows 11 / Linux)

Один процесс Python + SQLite WAL + статическая карта мира `docs/map.html` на бесплатном GitHub Pages.
Без Docker, PostgreSQL, Redis, Node.js, доменов и платных API. Потребляет ~50–120 МБ ОЗУ.

## Быстрый старт на Windows 11 (5 шагов)

1. **Установите Python 3.11 или 3.12** с [python.org](https://www.python.org/downloads/) (при установке **обязательно** отметьте `Add python.exe to PATH`).
2. **Запустите двойным кликом `scripts\win11_setup.bat`** — скрипт сам создаст `.venv`, установит 7 пакетов и создаст `.env` и `config.yaml`.
3. **Заполните `.env`** (откройте в Блокноте):
   * `BOT_TOKEN` — токен от `@BotFather` (`/newbot`).
   * `ALLOWED_USER_IDS` и `ADMIN_CHAT_ID` — ваш числовой ID (узнайте у `@userinfobot`).
4. **Проверьте всё одним кликом:** запустите `scripts\win11_doctor.bat` (прогонит автотесты, проверит Telegram, курс НБРБ, Kufar и Onliner).
5. **Запустите бота:** двойной клик по `scripts\win11_run.bat`. При первом запуске бот проведёт тихую индексацию без спама.

### Включение интерактивной карты мира (GitHub Pages, бесплатно)
1. Загрузите папку в публичный репозиторий на GitHub (`.env`, `config.yaml` и `data/*.db` уже в `.gitignore`).
2. Откройте в репозитории **Settings → Pages → Branch: `main`, папка `/docs` → Save**.
3. Скопируйте ссылку `https://<ваш-логин>.github.io/<репозиторий>/map.html` и впишите её в `.env` в строку `MAP_WEBAPP_URL=...` (уберите `#` в начале строки).

### Автозапуск 24/7 в фоне на Windows 11 (без чёрного окна)
Откройте PowerShell в папке проекта и выполните:
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\win11_autostart_install.ps1
Start-ScheduledTask -TaskName FlatRadarBot
```
Логи фоновой работы сохраняются в `data\bot.log`. Удалить автозапуск: `scripts\win11_autostart_remove.ps1`.
