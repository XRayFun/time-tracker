"""Расчёт длительностей по датам и месячным показателям (TimeCalculator)."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta

from .errors import ValidationError
from .models import DayCalculation, DayRule, MonthCalculation, WorkInterval
from .time import MOSCOW_TZ, require_moscow_datetime

ONE_DAY = timedelta(days=1)


class TimeCalculator:
    """Чистые расчёты: разбиение интервалов, дневные и месячные показатели.

    Все вычисления — в точных секундах. Арифметика выполняется над
    моментами времени (UTC-эквиваленты осей), поэтому результат не зависит
    от часового пояса Windows: у всех меток фиксированное смещение +03:00.
    """

    def split_interval(
        self,
        interval: WorkInterval,
        range_start: datetime,
        range_end: datetime,
        now: datetime,
        include_active: bool = True,
    ) -> dict[date, int]:
        """Длительности исходного интервала по московским датам внутри диапазона.

        Диапазон полуинтервальный: [range_start; range_end). Активный
        интервал учитывается до момента ``now`` без изменения его
        ``end_at``; при ``include_active=False`` исключается. Удалённые
        интервалы не участвуют. Возвращаются только даты с ненулевой
        длительностью; идентификатор исходной записи не дублируется.
        """
        if interval.deleted_at is not None:
            return {}
        range_start = require_moscow_datetime(range_start)
        range_end = require_moscow_datetime(range_end)
        now = require_moscow_datetime(now)
        start = interval.start_at
        end = interval.end_at
        if end is None:
            if not interval.active:
                return {}
            if not include_active:
                return {}
            end = now
        if range_end <= range_start:
            return {}
        clipped_start = max(start, range_start)
        clipped_end = min(end, range_end)
        if clipped_end <= clipped_start:
            return {}
        parts: dict[date, int] = {}
        cursor = clipped_start
        while cursor < clipped_end:
            midnight = _next_midnight(cursor)
            piece_end = min(midnight, clipped_end)
            seconds = int((piece_end - cursor).total_seconds())
            if seconds > 0:
                day = cursor.date()
                parts[day] = parts.get(day, 0) + seconds
            cursor = piece_end
        return parts

    def calculate_range(
        self,
        start_date: date,
        end_date: date,
        intervals: list[WorkInterval],
        rules: list[DayRule],
        now: datetime,
        include_active: bool = True,
    ) -> list[DayCalculation]:
        """Дневные показатели за диапазон дат, обе границы включительно."""
        now = require_moscow_datetime(now)
        if end_date < start_date:
            raise ValidationError(
                "Конец диапазона не может быть раньше начала",
                code="INVALID_DATE_RANGE",
            )
        rules_by_date = {rule.date: rule for rule in rules}
        range_start = _day_start(start_date)
        range_end = _day_start(end_date) + ONE_DAY
        parts_by_day: dict[date, dict[int, int]] = {}
        for interval in intervals:
            parts = self.split_interval(interval, range_start, range_end, now, include_active)
            for day, seconds in parts.items():
                day_parts = parts_by_day.setdefault(day, {})
                day_parts[interval.id] = day_parts.get(interval.id, 0) + seconds
        calculations: list[DayCalculation] = []
        day = start_date
        while day <= end_date:
            rule = rules_by_date.get(day)
            if rule is None:
                raise ValidationError(
                    f"Для даты {day.isoformat()} не задано правило графика",
                    code="RULE_NOT_FOUND",
                )
            day_parts = parts_by_day.get(day, {})
            worked = sum(day_parts.values(), 0)
            norm = rule.norm_minutes * 60
            calculations.append(
                DayCalculation(
                    date=day,
                    rule=rule,
                    worked_seconds=worked,
                    norm_seconds=norm,
                    overtime_seconds=max(worked - norm, 0),
                    shortfall_seconds=max(norm - worked, 0),
                    interval_ids=sorted(day_parts),
                )
            )
            day += ONE_DAY
        return calculations

    def calculate_month(
        self,
        month: str,
        intervals: list[WorkInterval],
        rules: list[DayRule],
        now: datetime,
        include_active: bool = True,
    ) -> MonthCalculation:
        """Месячные показатели с пересечением интервала с календарным месяцем.

        Текущий месяц — промежуточный: учитываются даты через текущую
        московскую дату включительно. Будущий месяц отклоняется.
        """
        now = require_moscow_datetime(now)
        year, month_number = _parse_month(month)
        first_day = date(year, month_number, 1)
        next_month_year, next_month_number = (
            (year + 1, 1) if month_number == 12 else (year, month_number + 1)
        )
        month_end = _day_start(date(next_month_year, next_month_number, 1))
        today = now.date()
        interim = (year, month_number) == (today.year, today.month)
        if (year, month_number) > (today.year, today.month):
            raise ValidationError(
                "Отчёт за будущий месяц не поддерживается",
                code="REPORT_PERIOD_IN_FUTURE",
            )
        if interim:
            last_included_date = today
        else:
            last_included_date = date(year, month_number, calendar.monthrange(year, month_number)[1])
        days = self.calculate_range(
            first_day,
            last_included_date,
            intervals,
            rules,
            now,
            include_active,
        )
        worked_month = sum(day.worked_seconds for day in days)
        norm_month = sum(day.norm_seconds for day in days)
        overtime_month = sum(day.overtime_seconds for day in days)
        shortfall_month = sum(day.shortfall_seconds for day in days)
        balance_month = worked_month - norm_month
        used_ids = {interval_id for day in days for interval_id in day.interval_ids}
        month_intervals = [interval for interval in intervals if interval.id in used_ids]
        excluded_active_ids = (
            []
            if include_active
            else sorted(
                interval.id
                for interval in intervals
                if interval.active
                and _overlaps_window(interval, now, _day_start(first_day), month_end)
            )
        )
        return MonthCalculation(
            month=month,
            generated_at=now,
            days=days,
            intervals=month_intervals,
            worked_seconds=worked_month,
            norm_seconds=norm_month,
            overtime_seconds=overtime_month,
            shortfall_seconds=shortfall_month,
            balance_seconds=balance_month,
            days_with_records=sum(1 for day in days if day.worked_seconds > 0),
            interval_count=len(month_intervals),
            interim=interim,
            include_active=include_active,
            excluded_active_interval_ids=excluded_active_ids,
        )


def _day_start(day: date) -> datetime:
    """Начало московских календарных суток как момент времени."""
    return datetime(day.year, day.month, day.day, tzinfo=MOSCOW_TZ)


def _next_midnight(moment: datetime) -> datetime:
    """Следующая московская полночь строго после ``moment``."""
    return _day_start(moment.date()) + ONE_DAY


def _overlaps_window(
    interval: WorkInterval,
    now: datetime,
    window_start: datetime,
    window_end: datetime,
) -> bool:
    end = interval.end_at if interval.end_at is not None else now
    return interval.start_at < window_end and end > window_start


def _parse_month(month: str) -> tuple[int, int]:
    try:
        year_text, month_text = month.split("-")
        year = int(year_text)
        month_number = int(month_text)
    except (AttributeError, ValueError) as exc:
        raise ValidationError(
            "Месяц должен быть в формате YYYY-MM",
            code="INVALID_MONTH",
        ) from exc
    if not 1 <= month_number <= 12:
        raise ValidationError("Номер месяца должен быть в диапазоне 1..12", code="INVALID_MONTH")
    return year, month_number
