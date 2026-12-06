"""Импорт одного месяца рабочего времени из Google Sheets «Работа».

Запуск без --apply только читает Sheets и backend и показывает план. Запись
выполняется через единый REST API с детерминированным Idempotency-Key; повтор
пропускает точно совпадающие интервалы. Обед исключается явным разбиением смены
на сегменты по фактическому пересечению с диапазоном обеда из профиля настроек
(по умолчанию 13:00–14:00); непрерывные legacy-записи исправляются через
--repair-continuous с версионными PATCH и возобновляемым последующим импортом.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from time_tracker.domain.settings import parse_wall_time
from time_tracker.domain.time import MOSCOW_TZ, format_moscow
from time_tracker.ui.api_client import DEFAULT_BASE_URL, ApiClient

SPREADSHEET_ID = "1005ugcWwfK1ymN9ylyKiFR1SR4T2hnjidNogA0gMhqo"
GOOGLE_KEY = ROOT.parents[1] / "_secrets" / "google" / "gcp-sa-key.json"
LEGACY_LUNCH_START = time(13)
LEGACY_LUNCH_END = time(14)
DAY_START_COLUMNS = (2, 5, 8, 11, 14, 17, 20)
FALSE = "FALSE"


class ImportDataError(ValueError):
    """Ошибка структуры входных данных или конфликта импорта."""


@dataclass(frozen=True, slots=True)
class SourcedInterval:
    day: date
    start_at: datetime
    end_at: datetime
    expected_work_seconds: int
    source_row: int
    source_column: int
    deduct_lunch: bool = True
    sheet_duration_seconds: int | None = None
    sheet_duration_overridden: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return format_moscow(self.start_at), format_moscow(self.end_at)

    @property
    def tracked_seconds(self) -> int:
        return int((self.end_at - self.start_at).total_seconds())


@dataclass(frozen=True, slots=True)
class ImportSegment:
    """Атомарная запись для API после исключения обеда 13:00–14:00."""

    day: date
    start_at: datetime
    end_at: datetime

    @property
    def key(self) -> tuple[str, str]:
        return format_moscow(self.start_at), format_moscow(self.end_at)

    @property
    def tracked_seconds(self) -> int:
        return int((self.end_at - self.start_at).total_seconds())


@dataclass(frozen=True, slots=True)
class DayOffInstruction:
    day: date
    comment: str


@dataclass(frozen=True, slots=True)
class ImportPlan:
    to_create: list[ImportSegment]
    already_present: list[ImportSegment]
    existing_items: list[dict[str, Any]]


def _cell(rows: Sequence[Sequence[Any]], row: int, column: int) -> Any:
    if row < 0 or row >= len(rows) or column - 1 < 0:
        return ""
    values = rows[row]
    return values[column - 1] if column <= len(values) else ""


def _parse_clock(value: Any, *, cell: str) -> time:
    text = str(value).strip()
    parts = text.split(":")
    try:
        if len(parts) == 2:
            hour, minute = map(int, parts)
            return time(hour, minute)
        if len(parts) == 3:
            hour, minute, second = map(int, parts)
            return time(hour, minute, second)
    except ValueError:
        pass
    raise ImportDataError(f"{cell}: ожидается время ЧЧ:ММ, получено {text!r}")


def _is_zero_clock(value: Any) -> bool:
    parts = str(value).strip().split(":")
    if len(parts) not in (2, 3):
        return False
    try:
        return all(int(part) == 0 for part in parts)
    except ValueError:
        return False


def _duration_seconds(value: Any, *, cell: str) -> int:
    text = str(value).strip()
    parts = text.split(":")
    try:
        if len(parts) == 2:
            return (int(parts[0]) * 60 + int(parts[1])) * 60
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        pass
    raise ImportDataError(f"{cell}: некорректная длительность {text!r}")


def _resolve_lunch(
    lunch_start: time | None, lunch_end: time | None
) -> tuple[time, time]:
    start = lunch_start if lunch_start is not None else LEGACY_LUNCH_START
    end = lunch_end if lunch_end is not None else LEGACY_LUNCH_END
    if end <= start:
        raise ImportDataError(
            "Диапазон обеда пуст или некорректен: обед должен заканчиваться "
            "позже начала в пределах одних суток; обед через полночь не поддерживается"
        )
    return start, end


def _lunch_overlap_windows(
    start_at: datetime,
    end_at: datetime,
    lunch_start: time | None = None,
    lunch_end: time | None = None,
) -> list[tuple[datetime, datetime]]:
    """Реальные пересечения смены с диапазоном обеда, без выдумывания полного часа.

    Обед задаётся в пределах одних суток (модель backend не допускает пустой
    диапазон и переход через полночь); окно повторяется ежедневно в московском
    времени, поэтому ночные смены получают обед следующего дня.
    """
    lunch_start, lunch_end = _resolve_lunch(lunch_start, lunch_end)
    lunch_seconds = (
        datetime.combine(date.min, lunch_end) - datetime.combine(date.min, lunch_start)
    )
    window_start = datetime.combine(start_at.date(), lunch_start, tzinfo=MOSCOW_TZ)
    while window_start + lunch_seconds <= start_at:
        window_start += timedelta(days=1)
    windows: list[tuple[datetime, datetime]] = []
    while window_start < end_at:
        overlap_start = max(start_at, window_start)
        overlap_end = min(end_at, window_start + lunch_seconds)
        if overlap_start < overlap_end:
            windows.append((overlap_start, overlap_end))
        window_start += timedelta(days=1)
    return windows


def parse_month_sheet(
    rows: Sequence[Sequence[Any]],
    month: str,
    *,
    no_lunch_dates: Iterable[int] | None = None,
    force_lunch_dates: Iterable[int] | None = None,
    lunch_start: time | None = None,
    lunch_end: time | None = None,
) -> list[SourcedInterval]:
    """Разбирает семь дневных блоков и проверяет формулу «минус обед».

    В шаблоне «Работа» между строкой дат и строкой start/end находится пустая
    строка, поэтому времена читаются смещением +2 относительно даты. Обед
    вычитается по фактическому пересечению с диапазоном lunch_start–lunch_end
    (по умолчанию 13:00–14:00); метки времени листа не переписываются.
    """
    try:
        month_number, year = (int(part) for part in month.split("."))
        date(year, month_number, 1)
    except (ValueError, TypeError) as exc:
        raise ImportDataError("Месяц должен иметь формат MM.YYYY, например 04.2026") from exc
    if not re.fullmatch(r"\d{2}\.\d{4}", month):
        raise ImportDataError("Месяц должен иметь формат MM.YYYY, например 04.2026")
    no_lunch_days = set(no_lunch_dates or ())
    override_lunch_days = set(force_lunch_dates or ())
    if no_lunch_days & override_lunch_days:
        raise ImportDataError("--no-lunch-date и --force-lunch-date конфликтуют на одной дате")

    answer: list[SourcedInterval] = []
    seen_dates: set[date] = set()
    for row_index in range(len(rows)):
        for column in DAY_START_COLUMNS:
            raw_day = str(_cell(rows, row_index, column)).strip()
            if not re.fullmatch(r"\d{1,2}", raw_day):
                continue
            try:
                day = date(year, month_number, int(raw_day))
            except ValueError as exc:
                raise ImportDataError(
                    f"Строка {row_index + 1}: {raw_day} не является датой {month}"
                ) from exc

            start_raw = _cell(rows, row_index + 2, column)
            end_raw = _cell(rows, row_index + 2, column + 1)
            start_text = str(start_raw).strip().upper()
            end_text = str(end_raw).strip().upper()
            if (not start_text or start_text == FALSE) and (not end_text or end_text == FALSE):
                continue
            if (not start_text or start_text == FALSE) or (not end_text or end_text == FALSE):
                raise ImportDataError(
                    f"{day.isoformat()}: пара start/end неполная ({start_raw!r}, {end_raw!r})"
                )
            if _is_zero_clock(start_raw) and _is_zero_clock(end_raw):
                # Отгул: норма этого дня остаётся, нулевых интервалов не создаём.
                continue
            if day in seen_dates:
                raise ImportDataError(f"{day.isoformat()}: дата встречается дважды")

            start_time = _parse_clock(start_raw, cell=f"{day.isoformat()} start")
            end_time = _parse_clock(end_raw, cell=f"{day.isoformat()} end")
            start_at = datetime.combine(day, start_time, tzinfo=MOSCOW_TZ)
            end_at = datetime.combine(day, end_time, tzinfo=MOSCOW_TZ)
            if end_at <= start_at:
                if end_at == start_at:
                    raise ImportDataError(f"{day.isoformat()}: пустой интервал start=end")
                end_at += timedelta(days=1)
            deduct_lunch = day.day not in no_lunch_days
            sheet_duration_overridden = day.day in override_lunch_days
            lunch_seconds = (
                sum(
                    int((overlap_end - overlap_start).total_seconds())
                    for overlap_start, overlap_end in _lunch_overlap_windows(
                        start_at, end_at, lunch_start, lunch_end
                    )
                )
                if deduct_lunch
                else 0
            )
            expected_work_seconds = int((end_at - start_at).total_seconds()) - lunch_seconds
            if expected_work_seconds <= 0:
                raise ImportDataError(f"{day.isoformat()}: интервал не превышает длительность обеда")
            source_duration = _duration_seconds(
                _cell(rows, row_index + 2, column + 2),
                cell=f"{day.isoformat()} duration",
            )
            if expected_work_seconds != source_duration and not sheet_duration_overridden:
                raise ImportDataError(
                    f"{day.isoformat()}: end−start−обед = {expected_work_seconds} сек, "
                    f"в листе {source_duration} сек; если это ручное исключение, "
                    "подтвердите --no-lunch-date или --force-lunch-date"
                )
            seen_dates.add(day)
            answer.append(
                SourcedInterval(
                    day=day,
                    start_at=start_at,
                    end_at=end_at,
                    expected_work_seconds=expected_work_seconds,
                    source_row=row_index + 1,
                    source_column=column,
                    deduct_lunch=deduct_lunch,
                    sheet_duration_seconds=source_duration,
                    sheet_duration_overridden=sheet_duration_overridden,
                )
            )

    answer.sort(key=lambda item: item.start_at)
    if not answer:
        raise ImportDataError(f"Лист {month}: не найдено ни одного полного рабочего интервала")
    return answer


def zero_duration_leave_days(rows: Sequence[Sequence[Any]], month: str) -> list[date]:
    """Даты 0:00–0:00 — без факта работы, но без изменения нормы дня."""
    year, month_number = int(month[3:]), int(month[:2])
    answer: list[date] = []
    for row_index in range(len(rows)):
        for column in DAY_START_COLUMNS:
            raw_day = str(_cell(rows, row_index, column)).strip()
            if not re.fullmatch(r"\d{1,2}", raw_day):
                continue
            start_raw = _cell(rows, row_index + 2, column)
            end_raw = _cell(rows, row_index + 2, column + 1)
            if not (_is_zero_clock(start_raw) and _is_zero_clock(end_raw)):
                continue
            day = date(year, month_number, int(raw_day))
            if day in answer:
                raise ImportDataError(f"{day.isoformat()}: повторная запись 0:00–0:00")
            answer.append(day)
    return sorted(answer)


def expand_sourced(
    sourced: Iterable[SourcedInterval],
    lunch_start: time | None = None,
    lunch_end: time | None = None,
) -> list[ImportSegment]:
    """Исключает реальное пересечение смены с диапазоном обеда (по умолчанию 13:00–14:00)."""
    segments: list[ImportSegment] = []
    for source in sourced:
        if not source.deduct_lunch:
            # Явный no_lunch: смена остаётся непрерывной, ничего не вычитаем.
            segments.append(
                ImportSegment(day=source.day, start_at=source.start_at, end_at=source.end_at)
            )
            continue
        windows = _lunch_overlap_windows(source.start_at, source.end_at, lunch_start, lunch_end)
        if len(windows) > 1:
            raise ImportDataError(
                f"{source.day.isoformat()}: смена содержит больше одного обеда; "
                "нужен ручной разбор"
            )
        if not windows:
            segments.append(
                ImportSegment(day=source.day, start_at=source.start_at, end_at=source.end_at)
            )
            continue
        window_start, window_end = windows[0]
        parts = ((source.start_at, window_start), (window_end, source.end_at))
        segments.extend(
            ImportSegment(day=source.day, start_at=start, end_at=end)
            for start, end in parts
            if start < end
        )
    return segments


def _existing_key(item: dict[str, Any]) -> tuple[str, str | None]:
    start = str(item.get("start_at") or "")
    end = str(item.get("end_at") or "") or None
    return start, end


def make_plan(client: ApiClient, month: str, segments: Iterable[ImportSegment]) -> ImportPlan:
    """Сопоставляет весь месяц до записи и отклоняет любые конфликты заранее."""
    from time_tracker.domain.time import parse_moscow_datetime

    api_month = f"{month[3:]}-{month[:2]}"
    result = client.list_intervals(month=api_month, include_deleted=False, limit=500)
    existing = list(result.get("items") or [])
    if int(result.get("total") or 0) > len(existing):
        raise ImportDataError("Месяц содержит больше 500 записей; импорт остановлен до пагинации")
    exact_keys = {_existing_key(item) for item in existing}
    requested = list(segments)
    to_create = [item for item in requested if item.key not in exact_keys]
    present = [item for item in requested if item.key in exact_keys]

    existing_ranges: list[tuple[datetime, datetime | None, Any]] = []
    for item in existing:
        start_raw = item.get("start_at")
        if not start_raw:
            continue
        end_raw = item.get("end_at")
        existing_ranges.append(
            (
                parse_moscow_datetime(str(start_raw)),
                parse_moscow_datetime(str(end_raw)) if end_raw else None,
                item.get("id"),
            )
        )
    for new_item in to_create:
        for start_at, end_at, interval_id in existing_ranges:
            if new_item.start_at < (end_at or datetime.max.replace(tzinfo=MOSCOW_TZ)) and start_at < new_item.end_at:
                raise ImportDataError(
                    f"{new_item.day.isoformat()}: новый интервал пересекается с существующим "
                    f"id={interval_id}; ничего не записано"
                )
    return ImportPlan(to_create=to_create, already_present=present, existing_items=existing)


def _import_key(spreadsheet_id: str, month: str, interval: ImportSegment) -> str:
    stable = f"{spreadsheet_id}|{month}|{interval.key[0]}|{interval.key[1]}".encode("utf-8")
    return "sheets-import-" + hashlib.sha256(stable).hexdigest()[:24]


def apply_day_offs(
    client: ApiClient,
    month: str,
    instructions: Iterable[DayOffInstruction],
) -> int:
    """Явные выходные (например, 12.06); нулевые отгулы сюда не входят."""
    api_month = f"{month[3:]}-{month[:2]}"
    rules = {str(rule.get("date")): rule for rule in client.calendar_days(api_month)}
    changed = 0
    for instruction in sorted(instructions, key=lambda item: item.day):
        key = instruction.day.isoformat()
        current = rules.get(key, {})
        if current.get("kind") == "DAY_OFF" and int(current.get("norm_minutes") or 0) == 0:
            continue
        stable = f"{month}|{key}|DAY_OFF|{instruction.comment}".encode("utf-8")
        client.put_calendar_day(
            key,
            "DAY_OFF",
            0,
            instruction.comment,
            idempotency_key="sheets-day-off-" + hashlib.sha256(stable).hexdigest()[:24],
        )
        changed += 1
    return changed


def apply_import(client: ApiClient, plan: ImportPlan, *, spreadsheet_id: str, month: str) -> int:
    created = 0
    for interval in plan.to_create:
        client.create_interval(
            *interval.key,
            idempotency_key=_import_key(spreadsheet_id, month, interval),
        )
        created += 1
    return created


def split_existing_continuous(
    client: ApiClient,
    month: str,
    sourced: Sequence[SourcedInterval],
    *,
    apply: bool,
    lunch_start: time | None = None,
    lunch_end: time | None = None,
) -> int:
    """Сокращает legacy start→end до первого обеденного сегмента.

    Только записи, точно совпадающие с исходным интервалом листа. Новые части
    после обеда создаёт обычный apply_import, поэтому операция возобновляема.
    """
    from time_tracker.domain.time import parse_moscow_datetime

    api_month = f"{month[3:]}-{month[:2]}"
    result = client.list_intervals(month=api_month, include_deleted=False, limit=500)
    existing = list(result.get("items") or [])
    by_key = {_existing_key(item): item for item in existing}
    operations: list[tuple[int, int, str]] = []
    for source in sourced:
        legacy = by_key.get(source.key)
        if legacy is None:
            continue  # Уже разбито, либо запись создастся обычным импортом.
        first = expand_sourced([source], lunch_start, lunch_end)[0]
        if first.key in by_key and int(by_key[first.key]["id"]) != int(legacy["id"]):
            raise ImportDataError(
                f"{source.day.isoformat()}: уже есть другой первый сегмент id="
                f"{by_key[first.key]['id']}; ничего не изменено"
            )
        existing_id = int(legacy["id"])
        for other in existing:
            if int(other["id"]) == existing_id:
                continue
            other_start = parse_moscow_datetime(str(other["start_at"]))
            other_end = (
                parse_moscow_datetime(str(other["end_at"]))
                if other.get("end_at")
                else datetime.max.replace(tzinfo=MOSCOW_TZ)
            )
            if source.start_at < other_end and other_start < first.end_at:
                raise ImportDataError(
                    f"{source.day.isoformat()}: запрет пересечения при разбиении с "
                    f"id={other['id']}; ничего не изменено"
                )
        operations.append((existing_id, int(legacy.get("version") or 1), first.key[1]))

    if not apply:
        return len(operations)
    for interval_id, version, end_at in operations:
        stable = f"{month}|{interval_id}|{version}|{end_at}".encode("utf-8")
        key = "sheets-lunch-split-" + hashlib.sha256(stable).hexdigest()[:24]
        client.update_interval(
            interval_id,
            version,
            end_at=end_at,
            idempotency_key=key,
        )
    return len(operations)


def verify_import(
    client: ApiClient,
    sourced: Sequence[SourcedInterval],
    lunch_start: time | None = None,
    lunch_end: time | None = None,
) -> tuple[int, int]:
    """Проверяет все сегменты и сопоставляет лист с backend без времени обеда."""
    from time_tracker.domain.time import parse_moscow_datetime

    first_day = min(item.day for item in sourced)
    month = f"{first_day.year:04d}-{first_day.month:02d}"
    result = client.list_intervals(month=month, include_deleted=False, limit=500)
    by_key = {_existing_key(item): item for item in result.get("items") or []}
    expected_total = sum(interval.expected_work_seconds for interval in sourced)
    tracked_total = 0
    for segment in expand_sourced(sourced, lunch_start, lunch_end):
        actual = by_key.get(segment.key)
        if actual is None:
            raise ImportDataError(
                f"После импорта не найден сегмент {segment.day.isoformat()} {segment.key}"
            )
        actual_start = parse_moscow_datetime(segment.key[0])
        actual_end = parse_moscow_datetime(segment.key[1])
        expected_duration = int((actual_end - actual_start).total_seconds())
        actual_duration = actual.get("duration_seconds")
        if actual_duration != expected_duration:
            raise ImportDataError(
                f"{segment.day.isoformat()}: backend duration={actual_duration}, "
                f"ожидалось {expected_duration}"
            )
        tracked_total += int(actual_duration)
    if tracked_total != expected_total:
        raise ImportDataError(
            f"Итог листа {expected_total} сек не совпал с backend {tracked_total} сек"
        )
    return expected_total, tracked_total


def read_sheet(month: str, *, spreadsheet_id: str = SPREADSHEET_ID) -> list[list[Any]]:
    try:
        import gspread
    except ImportError as exc:
        raise ImportDataError("Установите опциональную зависимость: -e .[sheets]") from exc
    if not GOOGLE_KEY.is_file():
        raise ImportDataError(f"Не найден ключ сервисного аккаунта: {GOOGLE_KEY}")
    client = gspread.service_account(filename=str(GOOGLE_KEY))
    book = client.open_by_key(spreadsheet_id)
    worksheet = book.worksheet(month)  # Точное имя, не случайный 04.2026.0.
    return worksheet.get_values()


def format_duration(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    return f"{hours} ч {remainder // 60:02d} мин"


def runtime_home(argument: str | None) -> Path:
    if argument:
        home = Path(argument).expanduser().resolve()
    elif os.environ.get("TIME_TRACKER_HOME"):
        home = Path(os.environ["TIME_TRACKER_HOME"]).expanduser().resolve()
    elif (ROOT / "dist" / "data" / "api-token").is_file():
        home = ROOT / "dist"
    else:
        home = ROOT
    os.environ["TIME_TRACKER_HOME"] = str(home)
    return home


def _default_lunch_window(client: Any) -> tuple[time, time]:
    """Читает диапазон обеда из профиля настроек backend.

    Недоступность профиля — не ошибка импорта: используется legacy 13:00–14:00.
    Пустой диапазон (start=end) backend считает ошибкой модели, поэтому импорт
    отклоняется явно, без молчаливого назначения нулевого обеда.
    """
    try:
        settings = client.get_default_settings()
    except Exception as exc:
        print(
            f"Профиль настроек недоступен ({exc}); используется обед по умолчанию 13:00–14:00",
            file=sys.stderr,
        )
        return LEGACY_LUNCH_START, LEGACY_LUNCH_END
    schedule = settings.get("schedule") if isinstance(settings, dict) else None
    if not isinstance(schedule, dict):
        return LEGACY_LUNCH_START, LEGACY_LUNCH_END
    lunch_start = parse_wall_time(schedule.get("lunch_start", ""), field="lunch_start")
    lunch_end = parse_wall_time(schedule.get("lunch_end", ""), field="lunch_end")
    if lunch_start == lunch_end:
        raise ImportDataError(
            "Профиль настроек задаёт пустой обед (start=end): backend не принимает "
            "пустой диапазон; укажите ненулевой обед в настройках или дату --no-lunch-date"
        )
    return lunch_start, lunch_end


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", default="04.2026", help="Лист MM.YYYY, например 04.2026")
    parser.add_argument("--apply", action="store_true", help="Выполнить запись; без флага только план")
    parser.add_argument(
        "--repair-continuous",
        action="store_true",
        help="Сократить старые непрерывные записи до 13:00 перед импортом остальных сегментов",
    )
    parser.add_argument(
        "--day-off",
        type=int,
        action="append",
        default=[],
        help="Число месяца, которое явно является выходным (норма 0), например --day-off 12",
    )
    parser.add_argument("--day-off-comment", default="Выходной")
    parser.add_argument(
        "--no-lunch-date",
        type=int,
        action="append",
        default=[],
        help="Число месяца, где обед НЕ исключается (явное исключение, например выходной)",
    )
    parser.add_argument(
        "--force-lunch-date",
        type=int,
        action="append",
        default=[],
        help="Число месяца, где исключаем 13:00–14:00 по меткам даже при конфликте с итоговой ячейкой",
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--runtime-home", help="Каталог data/api-token (по умолчанию autostart dist или проект)")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    try:
        rows = read_sheet(args.month)
        home = runtime_home(args.runtime_home)
        client = ApiClient(args.base_url)
        lunch_start, lunch_end = _default_lunch_window(client)
        if (lunch_start, lunch_end) != (LEGACY_LUNCH_START, LEGACY_LUNCH_END):
            print(f"Обед из профиля настроек: {lunch_start:%H:%M}–{lunch_end:%H:%M}")
        sourced = parse_month_sheet(
            rows,
            args.month,
            no_lunch_dates=args.no_lunch_date,
            force_lunch_dates=args.force_lunch_date,
            lunch_start=lunch_start,
            lunch_end=lunch_end,
        )
        segments = expand_sourced(sourced, lunch_start, lunch_end)
        leave_days = zero_duration_leave_days(rows, args.month)
        year, month_number = int(args.month[3:]), int(args.month[:2])
        day_offs = [
            DayOffInstruction(day=date(year, month_number, day), comment=args.day_off_comment)
            for day in sorted(set(args.day_off))
        ]
        if any(item.day in leave_days for item in day_offs):
            raise ImportDataError(
                "--day-off конфликтует с записью 0:00–0:00: отгул сохраняет норму рабочего дня"
            )
        print(f"Источник: Работа / {args.month}; дней: {len(sourced)}, интервалов: {len(segments)}")
        print(f"Рабочие часы после правил обеда: {format_duration(sum(i.expected_work_seconds for i in sourced))}")
        if args.no_lunch_date:
            print("Даты без вычитания обеда: " + ", ".join(str(day) for day in sorted(set(args.no_lunch_date))))
        for interval in sourced:
            if interval.sheet_duration_overridden and interval.sheet_duration_seconds != interval.expected_work_seconds:
                print(
                    f"ПРЕДУПРЕЖДЕНИЕ {interval.day.isoformat()}: в листе "
                    f"{format_duration(interval.sheet_duration_seconds or 0)}, "
                    f"по явному правилу импорта {format_duration(interval.expected_work_seconds)}"
                )
        if leave_days:
            print(
                "Отгулы 0:00–0:00 без интервалов и с исходной нормой: "
                + ", ".join(day.isoformat() for day in leave_days)
            )
        if day_offs:
            print(
                "Явные выходные с нормой 0: "
                + ", ".join(item.day.isoformat() for item in day_offs)
            )
        for interval in sourced:
            parts = [segment for segment in segments if segment.day == interval.day]
            times = " + ".join(f"{part.start_at:%H:%M}–{part.end_at:%H:%M}" for part in parts)
            print(
                f"  {interval.day.isoformat()} {times} "
                f"= {format_duration(interval.expected_work_seconds)}"
            )
        if args.repair_continuous:
            repaired = split_existing_continuous(
                client, args.month, sourced, apply=args.apply,
                lunch_start=lunch_start, lunch_end=lunch_end,
            )
            print(f"Непрерывных записей сократить до {lunch_start:%H:%M}: {repaired}")
            if not args.apply:
                print("Режим предварительного просмотра: записи НЕ изменены.")
                return 0
            print(f"Сокращено через PATCH: {repaired}")
        plan = make_plan(client, args.month, segments)
        print(f"Уже есть: {len(plan.already_present)}; создать: {len(plan.to_create)}; runtime: {home}")
        if not args.apply:
            print("Режим предварительного просмотра: записи НЕ изменены. Для импорта добавьте --apply.")
            return 0
        changed_day_offs = apply_day_offs(client, args.month, day_offs)
        created = apply_import(client, plan, spreadsheet_id=SPREADSHEET_ID, month=args.month)
        verified, tracked = verify_import(client, sourced, lunch_start, lunch_end)
        print(f"Явных выходных изменено: {changed_day_offs}")
        print(f"Создано: {created}; пропущено существующих: {len(plan.already_present)}")
        print(f"Проверено backend: {len(segments)} интервалов в {len(sourced)} рабочих днях")
        print(f"Рабочие часы после согласованных правил обеда: {format_duration(verified)}")
        print(f"Время интервалов backend: {format_duration(tracked)}")
    except Exception as exc:
        print(f"Ошибка импорта: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
