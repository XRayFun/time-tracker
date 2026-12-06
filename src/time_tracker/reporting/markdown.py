"""Рендер Markdown-отчёта о рабочем времени (TZ.md §14.4).

Форматирование значений выполняется из точных секунд округлением
half-up до ближайшей минуты; месячные итоги берутся из расчётной
модели, а не из суммы округлённых строк.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ..domain.models import DayCalculation, MonthCalculation, WorkInterval
from ..domain.schedule import WEEKLY_NORM_MINUTES
from ..domain.time import MOSCOW_TZ

WEEKDAY_COUNT = 7

MONTH_NAMES = (
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)

WEEKDAY_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")

ONE_DAY = timedelta(days=1)


def format_duration(seconds: int) -> str:
    """Длительность в виде ``N ч MM мин`` с округлением half-up до минуты."""
    minutes = (
        Decimal(int(seconds)) / Decimal(60)
    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    minutes = int(minutes)
    return f"{minutes // 60} ч {minutes % 60:02d} мин"


def format_balance(seconds: int) -> str:
    """Баланс со знаком; ноль отображается как ``0 ч 00 мин``."""
    if seconds < 0:
        return f"-{format_duration(-seconds)}"
    return format_duration(seconds)


def format_schedule_line(
    weekly_norm_minutes: tuple[int, ...] = WEEKLY_NORM_MINUTES,
) -> str:
    """Строка графика: ``пн–чт 8 ч 00 мин, пт 6 ч 45 мин, сб–вс выходные``."""
    groups: list[tuple[int, int, int]] = []
    index = 0
    while index < 7:
        end = index
        while end + 1 < 7 and weekly_norm_minutes[end + 1] == weekly_norm_minutes[index]:
            end += 1
        groups.append((index, end, weekly_norm_minutes[index]))
        index = end + 1
    parts = []
    for first, last, norm_minutes in groups:
        if first == last:
            name = WEEKDAY_SHORT[first]
        else:
            name = f"{WEEKDAY_SHORT[first]}–{WEEKDAY_SHORT[last]}"
        if norm_minutes == 0:
            parts.append(f"{name} выходные")
        else:
            parts.append(f"{name} {format_duration(norm_minutes * 60)}")
    return ", ".join(parts)


def weekly_norms_from_days(days: list[DayCalculation]) -> tuple[int, ...] | None:
    """Недельный шаблон из фактических TEMPLATE-правил месяца (по weekday).

    Возвращает None, если в месяце нет ни одного TEMPLATE-правила для какого-то
    дня недели (тогда вызывающий код откатывается к константам).
    """
    norms: list[int | None] = [None] * WEEKDAY_COUNT
    for day in days:
        if day.rule.source != "TEMPLATE":
            continue
        norms[day.rule.weekday] = day.rule.norm_minutes
    if any(norm is None for norm in norms):
        return None
    return tuple(int(norm) for norm in norms)  # type: ignore[arg-type]


def render_month_report(calculation: MonthCalculation) -> str:
    """Полный Markdown-отчёт по расчётной модели месяца."""
    year, month_number = _parse_month(calculation.month)
    generated = calculation.generated_at
    interval_by_id = {interval.id: interval for interval in calculation.intervals}

    lines: list[str] = []
    lines.append(
        f"# Отчёт о рабочем времени — {MONTH_NAMES[month_number - 1]} {year}"
    )
    lines.append("")
    lines.append(
        f"Сформирован: {generated.strftime('%d.%m.%Y %H:%M:%S')} "
        "(UTC+03:00, Europe/Moscow)"
    )
    weekly_norms = weekly_norms_from_days(calculation.days) or WEEKLY_NORM_MINUTES
    lines.append(f"График: {format_schedule_line(weekly_norms)}")
    if calculation.interim:
        lines.append("Статус: промежуточный отчёт за текущий месяц")
    else:
        lines.append("Статус: итоговый отчёт за прошедший месяц")
    lines.append("")
    lines.append("## Итоги")
    lines.append("")
    lines.append("| Показатель | Значение |")
    lines.append("|---|---:|")
    lines.append(f"| Отработано | {format_duration(calculation.worked_seconds)} |")
    lines.append(f"| Норма на дату отчёта | {format_duration(calculation.norm_seconds)} |")
    lines.append(f"| Переработка | {format_duration(calculation.overtime_seconds)} |")
    lines.append(f"| Недоработка | {format_duration(calculation.shortfall_seconds)} |")
    lines.append(f"| Баланс | {format_balance(calculation.balance_seconds)} |")
    lines.append(f"| Дней с записями | {calculation.days_with_records} |")
    lines.append(f"| Количество исходных интервалов | {calculation.interval_count} |")
    lines.append("")
    lines.append("## Детализация по дням")
    lines.append("")
    lines.append("| Дата | Интервалы | Отработано | Норма | Переработка | Недоработка |")
    lines.append("|---|---|---:|---:|---:|---:|")
    for day in calculation.days:
        row = _day_row(day, interval_by_id, generated, calculation.include_active)
        if row is not None:
            lines.append(row)
    lines.append("")
    lines.append("## Особые условия")
    lines.append("")
    lines.extend("- " + item for item in _special_conditions(calculation, interval_by_id))
    return "\n".join(lines) + "\n"


def _day_row(
    day: DayCalculation,
    interval_by_id: dict[int, WorkInterval],
    generated_at: datetime,
    include_active: bool,
) -> str | None:
    has_records = day.worked_seconds > 0
    is_override = day.rule.source == "OVERRIDE"
    if not has_records and not is_override:
        return None
    descriptions = [
        _describe_interval(interval_by_id[interval_id], day.date, generated_at)
        for interval_id in day.interval_ids
        if interval_id in interval_by_id
    ]
    if not descriptions:
        descriptions.append("—")
    elif is_override:
        descriptions.append(_override_marker(day))
    return (
        f"| {_format_date(day.date)}, {WEEKDAY_SHORT[day.date.weekday()]} "
        f"| {'; '.join(descriptions)} "
        f"| {format_duration(day.worked_seconds)} "
        f"| {format_duration(day.norm_seconds)} "
        f"| {format_duration(day.overtime_seconds)} "
        f"| {format_duration(day.shortfall_seconds)} |"
    )


def _describe_interval(
    interval: WorkInterval,
    day: date,
    generated_at: datetime,
) -> str:
    """Описание части интервала, приходящейся на московские сутки ``day``."""
    day_start = _day_start(day)
    day_end = day_start + ONE_DAY
    start = interval.start_at
    if interval.end_at is None:
        segment_start = max(start, day_start)
        if segment_start >= day_end or generated_at <= segment_start:
            return "весь день (незавершён)"
        if start.date() == day:
            return f"{start.strftime('%H:%M')}–… (незавершён)"
        return f"00:00–… (незавершён, через полночь)"
    end = interval.end_at
    segment_start = max(start, day_start)
    segment_end = min(end, day_end)
    if segment_end <= segment_start:
        return "—"
    if segment_start <= day_start and segment_end >= day_end:
        return "весь день (через полночь)"
    if start.date() == end.date():
        return f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')}"
    if start.date() == day:
        return (
            f"{start.strftime('%H:%M')}–{segment_end.strftime('%H:%M')} "
            "(через полночь)"
        )
    if end.date() == day:
        return (
            f"{segment_start.strftime('%H:%M')}–{end.strftime('%H:%M')} "
            "(через полночь)"
        )
    return "весь день (через полночь)"


def _override_marker(day: DayCalculation) -> str:
    if day.rule.kind == "DAY_OFF":
        return "выходной по исключению"
    return "рабочий день по исключению"


def _special_conditions(
    calculation: MonthCalculation,
    interval_by_id: dict[int, WorkInterval],
) -> list[str]:
    lines: list[str] = []

    override_parts = []
    for day in calculation.days:
        if day.rule.source != "OVERRIDE":
            continue
        if day.rule.kind == "DAY_OFF":
            part = f"{day.date.strftime('%d.%m')} — выходной по исключению"
        else:
            part = (
                f"{day.date.strftime('%d.%m')} — рабочий день "
                f"с нормой {format_duration(day.rule.norm_minutes * 60)}"
            )
        if day.rule.comment:
            part = f"{part} ({day.rule.comment})"
        override_parts.append(part)
    if override_parts:
        lines.append("; ".join(override_parts) + ".")

    workdays_without_records = [
        day.date.strftime("%d.%m")
        for day in calculation.days
        if day.rule.kind == "WORKDAY" and day.worked_seconds == 0
    ]
    if workdays_without_records:
        lines.append(
            "Рабочие дни без записей: " + ", ".join(workdays_without_records) + "."
        )

    active_counted = [
        interval
        for interval in calculation.intervals
        if interval.active and interval.id not in calculation.excluded_active_interval_ids
    ]
    if active_counted:
        parts = [
            f"#{interval.id} (начало {interval.start_at.strftime('%H:%M')} "
            f"{interval.start_at.strftime('%d.%m.%Y')})"
            for interval in active_counted
        ]
        lines.append("Незавершённые интервалы: " + ", ".join(parts) + ".")
    elif not calculation.excluded_active_interval_ids:
        lines.append("Незавершённых интервалов на момент формирования нет.")

    if calculation.excluded_active_interval_ids:
        parts = []
        for interval_id in calculation.excluded_active_interval_ids:
            interval = interval_by_id.get(interval_id)
            if interval is None:
                parts.append(f"#{interval_id}")
            else:
                parts.append(
                    f"#{interval.id} (начало {interval.start_at.strftime('%H:%M')} "
                    f"{interval.start_at.strftime('%d.%m.%Y')})"
                )
        lines.append(
            "Активные интервалы, не учтённые в расчёте: " + ", ".join(parts) + "."
        )

    boundary_parts = []
    for interval_id in calculation.boundary_interval_ids:
        interval = interval_by_id.get(interval_id)
        if interval is None:
            continue
        if interval.end_at is None:
            boundary_parts.append(
                f"#{interval.id} (с {interval.start_at.strftime('%d.%m %H:%M')}, незавершён)"
            )
        else:
            boundary_parts.append(
                f"#{interval.id} ({interval.start_at.strftime('%d.%m %H:%M')} – "
                f"{interval.end_at.strftime('%d.%m %H:%M')})"
            )
    if boundary_parts:
        lines.append(
            "Записи через полночь или границу месяца: "
            + "; ".join(boundary_parts)
            + "."
        )
    return lines


def _format_date(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=MOSCOW_TZ)


def _parse_month(month: str) -> tuple[int, int]:
    try:
        year_text, month_text = month.split("-")
        year = int(year_text)
        month_number = int(month_text)
    except (AttributeError, ValueError) as exc:
        raise ValueError("Месяц должен быть в формате YYYY-MM") from exc
    if not 1 <= month_number <= 12:
        raise ValueError("Номер месяца должен быть в диапазоне 1..12")
    return year, month_number
