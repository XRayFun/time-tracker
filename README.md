# Time Tracker

Локальное приложение учёта рабочего времени для Windows: desktop-интерфейс на PySide6 и локальный REST API на FastAPI для автоматизации агентами. Часовой пояс — `Europe/Moscow` (UTC+03:00), хранение — SQLite внутри каталога проекта. Полное ТЗ — [TZ.md](TZ.md).

## Содержание

- [Требования](#требования)
- [Установка](#установка)
- [Запуск backend и GUI](#запуск-backend-и-gui)
- [API-токен](#api-токен)
- [Swagger и авторизация](#swagger-и-авторизация)
- [Примеры API-запросов](#примеры-api-запросов)
- [Отчёты и резервные копии](#отчёты-и-резервные-копии)
- [Импорт месяца из Google Sheets](#импорт-месяца-из-google-sheets)
- [Тесты](#тесты)
- [Проверка безопасности](#проверка-безопасности)
- [Сборка PyInstaller](#сборка-pyinstaller)
- [System tray и автозапуск](#system-tray-и-автозапуск)
- [Модель безопасности](#модель-безопасности)

## Требования

- **Windows 10/11** (разработка проверяется на PowerShell 5.1+).
- **Python 3.12+** (поддерживается 3.12–3.13; см. `requires-python` в `pyproject.toml`).
- Права администратора **не требуются**.
- Внешние сервисы не используются; приложение полностью офлайн.

## Установка

Установка выполняется в изолированное виртуальное окружение внутри проекта (`.venv/`), глобальные пакеты Python не затрагиваются. Скрипты работают из любого текущего каталога — они определяют корень проекта по расположению файла.

```powershell
cd H:\_dev\local\time-tracker   # или откройте терминал где угодно
powershell -ExecutionPolicy Bypass -File H:\_dev\local\time-tracker\scripts\install.ps1
```

Скрипт создаёт `.venv`, устанавливает проект в режиме редактирования с зависимостями (`fastapi`, `uvicorn`, `PySide6`, `tzdata`, `pydantic`) и dev-инструментами (`pytest`, `httpx`). Для воспроизведения проверенного набора версий дополнительно зафиксирован `requirements.lock`: после создания `.venv` выполните `.venv\Scripts\python.exe -m pip install -r requirements.lock`, затем `.venv\Scripts\python.exe -m pip install -e . --no-deps`.

Пакет включает `tzdata`, поэтому определение зоны `Europe/Moscow` не зависит от системной базы часовых поясов Windows.

## Запуск backend и GUI

Backend и GUI — **отдельные процессы**. GUI при старте проверяет `/health` и может запустить backend сам, но ручной запуск ниже — штатный путь.

```powershell
# Терминал 1: backend (REST API на 127.0.0.1:8765)
powershell -ExecutionPolicy Bypass -File H:\_dev\local\time-tracker\scripts\run-api.ps1

# Терминал 2: GUI
powershell -ExecutionPolicy Bypass -File H:\_dev\local\time-tracker\scripts\run-ui.ps1
```

- Backend может работать без GUI — так работают агенты автоматизации.
- Одиночный клик по иконке в system tray переключает учёт тем же REST Toggle: «работа не идёт → идёт → не идёт».
- Правый клик открывает меню: «Открыть Time Tracker», явное Start/Stop-действие и «Выход». Закрытие главного окна скрывает его в tray без остановки учёта или опроса состояния.
- Запуск свёрнутым в tray: `.venv\Scripts\pythonw.exe -m time_tracker.ui.__main__ --start-minimized` для source-режима либо `dist\ui\ui.exe --start-minimized` для автономной сборки.
- Повторный запуск второй копии backend **блокируется** (одноэкземплярная блокировка через именованный мьютекс Windows).
- Runtime-данные (БД, токен, логи, бэкапы, отчёты) создаются внутри каталога проекта: `data/` и `reports/`. Для сборок PyInstaller их расположение управляется переменной `TIME_TRACKER_HOME` (в штатной структуре `dist/backend` + `dist/ui` по умолчанию используется общий каталог `dist`, поэтому backend и GUI видят одну БД и один токен).

## API-токен

При **первом запуске backend** автоматически:

1. создаётся каталог `data/`;
2. генерируется криптографически стойкий токен (`secrets.token_urlsafe`);
3. токен сохраняется в файл **`data/api-token`**.

Токен:

- не выводится в консоль и в логи никогда (логи проходят через фильтр, маскирующий `Authorization`, `Bearer`, `token=`, `api_key=` и т.п.);
- исключён из git (см. `.gitignore`);
- читается GUI и агентами локально из файла либо из переменной окружения `TIME_TRACKER_API_TOKEN`.

Для агентов — задать переменную окружения:

```powershell
# значение читается из data\api-token и подставляется вами; НЕ коммитить
$env:TIME_TRACKER_API_TOKEN = (Get-Content H:\_dev\local\time-tracker\data\api-token -Raw).Trim()
```

Не передавайте токен через аргументы командной строки процессов и не вставляйте его в скрипты, отчёты, коммиты.

## Swagger и авторизация

OpenAPI-схема и Swagger UI доступны локально с теми же ограничениями доступа:

- `http://127.0.0.1:8765/docs` — Swagger UI;
- `http://127.0.0.1:8765/openapi.json` — OpenAPI-схема.

В Swagger UI нажмите **Authorize** и введите:

```text
<token>
```

где `<token>` — содержимое `data\api-token` (подставьте значение сами; в документации и скриншотах оно не публикуется). Схема HTTP Bearer в Swagger добавляет префикс `Bearer` автоматически, поэтому в поле Authorize он не нужен. Без авторизации доступен только `GET /api/v1/health`.

## Примеры API-запросов

Базовый URL: `http://127.0.0.1:8765/api/v1`. Все примеры используют placeholder `<token>` — подставьте значение из `data\api-token`.

Проверка живости (без токена):

```powershell
Invoke-RestMethod http://127.0.0.1:8765/api/v1/health
```

### Состояние

```powershell
Invoke-RestMethod `
  -Uri http://127.0.0.1:8765/api/v1/tracking/state `
  -Headers @{ Authorization = "Bearer <token>" }
```

### Start / Stop

```powershell
# Начать работу (время возьмётся текущее московское)
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8765/api/v1/tracking/start `
  -Headers @{ Authorization = "Bearer <token>" }

# Завершить работу
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8765/api/v1/tracking/stop `
  -Headers @{ Authorization = "Bearer <token>" }
```

Явное время (обязательное смещение `+03:00`):

```powershell
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8765/api/v1/tracking/start `
  -Headers @{ Authorization = "Bearer <token>"; "Content-Type" = "application/json" } `
  -Body '{"start_at": "2026-12-03T09:00:00+03:00"}'
```

Коды ошибок состояния: `409 ACTIVE_INTERVAL_EXISTS` (Start при активном), `409 NO_ACTIVE_INTERVAL` (Stop без активного). Агентам рекомендуются явные Start/Stop вместо `toggle`.

### Записи за месяц

```powershell
Invoke-RestMethod `
  -Uri "http://127.0.0.1:8765/api/v1/intervals?month=2026-12" `
  -Headers @{ Authorization = "Bearer <token>" }
```

### Календарное исключение (рабочая суббота)

```powershell
Invoke-RestMethod -Method Put `
  -Uri http://127.0.0.1:8765/api/v1/calendar/days/2026-12-12 `
  -Headers @{ Authorization = "Bearer <token>"; "Content-Type" = "application/json" } `
  -Body '{"kind": "WORKDAY", "norm_minutes": 480, "comment": "Рабочая суббота"}'
```

Выходной в будний день: `"kind": "DAY_OFF", "norm_minutes": 0`. Сброс исключения: `Invoke-RestMethod -Method Delete ... -Uri .../calendar/days/2026-12-12`.

Перенос рабочего дня выполняется одной атомарной операцией: исходная дата становится выходной, целевая — рабочей с прежней нормой исходной даты. Не заменяйте её двумя самостоятельными `PUT`: между ними возможно частичное применение.

```powershell
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8765/api/v1/calendar/transfer `
  -Headers @{ Authorization = "Bearer <token>"; "Content-Type" = "application/json" } `
  -Body '{"source_date": "2026-12-07", "target_date": "2026-12-12", "comment": "Перенос рабочего дня"}'
```

### Месячный отчёт

```powershell
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8765/api/v1/reports/monthly `
  -Headers @{ Authorization = "Bearer <token>"; "Content-Type" = "application/json" } `
  -Body '{"month": "2026-12", "include_active": true, "save_to_file": true}'
```

Полный контракт — Swagger (`/docs`) и раздел 12 TZ.md.

## Отчёты и резервные копии

- Отчёты: `reports\work-time-YYYY-MM.md` (UTF-8, Markdown). Существующие файлы никогда не перезаписываются — при конфликте имени добавляется суффикс времени/порядковый номер.
- Резервные копии БД: `data\backups\`, одна копия в московские календарные сутки при первом запуске backend, хранятся последние 7. Дополнительная копия создаётся перед миграцией схемы.
- Логи backend: `data\logs\backend.log`, ротация 5 МБ × 5 файлов, UTF-8. В логи не попадают токены и значения `Authorization`.

## Импорт месяца из Google Sheets

Скрипт `scripts\import_google_month.py` переносит один лист из таблицы **«Работа»** через сервисный аккаунт проекта и REST API Time Tracker. Сам Google Sheet только читается; ячейки не изменяются. Зависимость `gspread` ставится с extras `sheets` (включена в штатный `install.ps1`), ключ используется из `H:\_dev\_secrets\google\gcp-sa-key.json` и не выводится.

```powershell
# 1. Предпросмотр: чтение Sheets и backend, без создания записей.
.venv\Scripts\python.exe scripts\import_google_month.py --month 04.2026

# 2. Только после сверки количества дней, интервалов и итоговых часов.
.venv\Scripts\python.exe scripts\import_google_month.py --month 04.2026 --apply
```

При включённом standalone-автозапуске токен автоматически берётся из `dist\data\api-token`; иначе — из `data\api-token`. Для другого runtime задайте `--runtime-home <каталог>` или `TIME_TRACKER_HOME`.

Шаблон листа содержит `start / end / отработанные часы`. Импортёр сравнивает эту длительность с `end−start−фактический_перерыв`, где перерыв — пересечение смены с московским `13:00–14:00`. У обычной дневной смены это час, у смены с `13:30` — только 30 минут, а у смены вне обеда — 0.

Например, `09:00–18:00` превращается в **два интервала `09:00–13:00` и `14:00–18:00`**, а не в девятичасовую непрерывную запись. Их суммарная длительность — 8 часов, как в Sheets. Перерыв не прибавляется к окончанию смены. Смена `13:30–18:10` даёт один интервал `14:00–18:10` = 4 ч 10 мин: пустая часть между `13:00` и `13:30` не создаётся. Части смен после полуночи рассчитываются по следующему календарному дню; ситуация более чем с одним пересекающимся обедом требует ручного разбора.

Лист `04.2026`, первоначально ошибочно перенесённый непрерывными интервалами, исправлен этим способом. Для аналогичной коррекции ранее импортированного месяца предусмотрен явный режим:

```powershell
# Предпросмотр, не меняет записи.
.venv\Scripts\python.exe scripts\import_google_month.py --month 04.2026 --repair-continuous
# Старые цельные записи сокращаются до 13:00, части после 14:00 добавляются через API.
.venv\Scripts\python.exe scripts\import_google_month.py --month 04.2026 --repair-continuous --apply
```

Для нового месяца `--repair-continuous` не нужен: сегменты до/после обеда создаются сразу. Повторный импорт распознаёт обе части и не дублирует записи; PATCH старых записей и создание сегментов имеют стабильные `Idempotency-Key`.

- `FALSE`/пустые блоки пропускаются; неполная пара start/end и несовпадение длительности — ошибка.
- `0:00–0:00`/`00:00–00:00` — **отгул без фактического времени**: интервал не создаётся, а норма рабочего дня из календаря сохраняется. Это позволяет компенсировать отгул переработками и не завышает фактические часы.
- Явный праздник/выходной задаётся отдельно флагом `--day-off N`: ставится `DAY_OFF`, норма 0. Например, `--day-off 12 --day-off-comment "Выходной"`. Он не должен дублироваться нулевой записью отгула в тот же день.
- Обычные смены разбиваются с исключением `13:00–14:00`. Если пользователь явно подтвердил исключение, `--no-lunch-date N` сохраняет всю смену одним интервалом, а `--force-lunch-date N` применяет обычный разрыв даже при несовпадении итоговой ячейки. Несоответствие до подтверждения останавливает импорт без записей; явный override отображается предупреждением в плане.
- Все увеличения времени остаются в `Europe/Moscow`, включая переход через полночь.
- Повторный импорт пропускает точные существующие интервалы. Каждое создание дополнительно защищено детерминированным `Idempotency-Key`.
- Любое пересечение с уже существующей записью останавливает импорт **до первой записи**. Уже записанные отдельные интервалы при повторном запуске не дублируются.
- После применения скрипт повторно читает месяц через backend и сверяет каждую дату, фактическую длительность и общий итог.

## Тесты

```powershell
& H:\_dev\local\time-tracker\.venv\Scripts\python.exe -m pytest H:\_dev\local\time-tracker\tests
```

Набор включает юнит-тесты расчётного ядра, хранилища, API-контрактов, сквозные приёмочные сценарии AC-01–AC-18, tray-клики/сворачивание/защиту от повторного запроса, а также тесты одноэкземплярной блокировки и маскирования секретов в логах. На Windows полный Qt-набор запускается в headless-режиме: перед `pytest` задайте `$env:QT_QPA_PLATFORM = "offscreen"`.

Для проверки реального HTTP и GUI-клиента при запущенном backend выполните `.venv\Scripts\python.exe scripts\smoke_live.py`. Сценарий откажется трогать уже активную запись, создаст один интервал с известным временем, завершит его одиночным кликом по tray-иконке и мягко удалит только созданную тестовую запись. Токен не выводится.

## Проверка безопасности

Read-only проверка работающего API — без изменений файрвола, роутера и конфигурации сервиса:

```powershell
powershell -ExecutionPolicy Bypass -File H:\_dev\local\time-tracker\scripts\run-api.ps1   # терминал 1
& H:\_dev\local\time-tracker\.venv\Scripts\python.exe H:\_dev\local\time-tracker\scripts\verify_security.py
```

Скрипт проверяет: `/health` отвечает; запросы без токена и с неверным токеном отклоняются (401); посторонний `Host` отклоняется; CORS-заголовки отсутствуют; LAN-адрес машины не обслуживает API (только loopback). Токен никогда не печатается скриптом.

## Сборка PyInstaller

```powershell
powershell -ExecutionPolicy Bypass -File H:\_dev\local\time-tracker\scripts\build.ps1
```

Результат:

- `dist\backend\backend.exe` — backend;
- `dist\ui\ui.exe` — GUI (windowed).

В сборку включена многоразмерная иконка `time-tracker.ico`: она используется как ресурс EXE на панели задач и как Qt-иконка system tray. Исходный вектор сохранён в `assets/time-tracker.svg`; после его изменения PNG и ICO пересоздаются локально командой `.venv\Scripts\python.exe scripts\generate_icons.py` (QtSvg + Pillow из build-зависимостей). У ICO проверяются размеры 16/24/32/48/64/128/256 px.

В сборку также включён пакет `tzdata`, поэтому зона `Europe/Moscow` работает без установленного Python и независимо от системной базы зон Windows. Runtime-данные (`data\`, `reports\`) находятся **вне** исполняемого файла — в общем каталоге `dist` штатной сборки либо в каталоге из `TIME_TRACKER_HOME`. Пользователю отдельная установка Python не требуется.

## System tray и автозапуск

Регистрация приложения в **HKCU** (без прав администратора, для текущего пользователя):

```powershell
powershell -ExecutionPolicy Bypass -File H:\_dev\local\time-tracker\scripts\install-autostart.ps1          # включить
powershell -ExecutionPolicy Bypass -File H:\_dev\local\time-tracker\scripts\install-autostart.ps1 -Remove  # отключить
```

Приоритет: `dist\ui\ui.exe --start-minimized`, если сборка есть; иначе `.venv\Scripts\pythonw.exe -m time_tracker.ui.__main__ --start-minimized`. При входе пользователя GUI стартует **без главного окна**, создаёт tray-иконку и при необходимости сам поднимает backend. Одиночный клик по иконке переключает учёт; открыть журнал можно через контекстное меню.

Скрипт заменяет прежний backend-only пункт `TimeTrackerBackend` и проверяет фактическое значение `HKCU\...\Run\TimeTracker`. `-Remove` удаляет оба пути автозапуска, но не останавливает уже работающие процессы.

## Модель безопасности

- Uvicorn слушает **только `127.0.0.1:8765`**; bind `0.0.0.0`, публикация в LAN/интернет и пробросы роутера запрещены.
- Все операции, кроме `GET /health`, требуют `Authorization: Bearer <token>`.
- CORS отключён; разрешены только ожидаемые локальные значения `Host`.
- Токен — один локальный пользователь, чтение/запись; хранится в `data/api-token` (gitignored), в логи не попадает.
- HTTPS внутри loopback не требуется.
- Второй экземпляр backend блокируется одноэкземплярной блокировкой (`time_tracker.api.process`).

## Структура

```text
local/time-tracker/
├── TZ.md                  # техническое задание
├── README.md              # этот файл
├── pyproject.toml
├── assets/                # исходный SVG, PNG и multi-size ICO для taskbar/tray
├── scripts/               # install / run / build / autostart / icons / tests / security
├── src/time_tracker/      # домен, приложение, API, UI, хранилище, отчёты
├── tests/
├── data/                  # runtime: БД, api-token, backups/, logs/ (вне git)
├── reports/               # месячные отчёты (вне git)
└── dist/                  # сборка PyInstaller (вне git)
```

Лицензия — MIT (см. [LICENSE](LICENSE)).
