"""Недельный шаблон нормы и календарные исключения (WorkSchedule)."""

from __future__ import annotations

import calendar
from datetime import date
from typing import Callable, Iterable

from .errors import ValidationError
from .models import CalendarOverride, DayRule
from .settings import DefaultSchedule

# Нормы недельного шаблона в минутах: пн–чт 480, пт 405, сб–вс 0.
WEEKLY_NORM_MINUTES: tuple[int, int, int, int, int, int, int] = (
    480,
    480,
    480,
    480,
    405,
    0,
    0,
)

DAY_OFF_MAX_NORM = 0
WORKDAY_MAX_NORM = 1440


class WorkSchedule:
    """Норма рабочего дня по недельному шаблону с заменой исключениями.

    ``profile_provider`` — необязательный callable, возвращающий актуальный
    ``DefaultSchedule`` (или None). Он опрашивается при каждом запросе правила,
    поэтому изменение профиля подхватывается без пересоздания объекта;
    ``rules_for_month`` фиксирует один снимок профиля на весь месяц.
    """

    def __init__(
        self,
        profile_provider: Callable[[], DefaultSchedule | None] | None = None,
    ) -> None:
        self._profile_provider = profile_provider

    def _profile_snapshot(self) -> DefaultSchedule | None:
        if self._profile_provider is None:
            return None
        return self._profile_provider()

    def _template_rule(self, day: date, profile: DefaultSchedule | None) -> DayRule:
        if profile is not None:
            entry = profile.days[day.weekday()]
            norm_minutes = entry.norm_minutes
            kind = entry.kind
        else:
            norm_minutes = WEEKLY_NORM_MINUTES[day.weekday()]
            kind = "WORKDAY" if norm_minutes > 0 else "DAY_OFF"
        return DayRule(
            date=day,
            weekday=day.weekday(),
            kind=kind,
            norm_minutes=norm_minutes,
            comment=None,
            source="TEMPLATE",
        )

    def rule_for(self, day: date, override: CalendarOverride | None = None) -> DayRule:
        if override is not None:
            if override.date != day:
                raise ValidationError(
                    "Исключение не соответствует дате",
                    code="OVERRIDE_DATE_MISMATCH",
                )
            self._validate_override(override)
            return DayRule(
                date=day,
                weekday=day.weekday(),
                kind=override.kind,
                norm_minutes=override.norm_minutes,
                comment=override.comment,
                source="OVERRIDE",
            )
        return self._template_rule(day, self._profile_snapshot())

    def rules_for_month(
        self,
        month: str,
        overrides: Iterable[CalendarOverride] = (),
    ) -> list[DayRule]:
        year, month_number = _parse_month(month)
        profile = self._profile_snapshot()
        by_date = {}
        for override in overrides:
            if override.date in by_date:
                raise ValidationError(
                    "Для даты допускается только одно исключение",
                    code="OVERRIDE_DUPLICATE",
                )
            self._validate_override(override)
            by_date[override.date] = override
        days_in_month = calendar.monthrange(year, month_number)[1]
        return [
            self._template_rule(date(year, month_number, day), profile)
            if date(year, month_number, day) not in by_date
            else self._override_rule(date(year, month_number, day), by_date[date(year, month_number, day)])
            for day in range(1, days_in_month + 1)
        ]

    def _override_rule(self, day: date, override: CalendarOverride) -> DayRule:
        return DayRule(
            date=day,
            weekday=day.weekday(),
            kind=override.kind,
            norm_minutes=override.norm_minutes,
            comment=override.comment,
            source="OVERRIDE",
        )

    @staticmethod
    def _validate_override(override: CalendarOverride) -> None:
        if override.kind == "DAY_OFF":
            if override.norm_minutes != DAY_OFF_MAX_NORM:
                raise ValidationError(
                    "Норма выходного дня должна быть 0",
                    code="INVALID_OVERRIDE_NORM",
                )
        elif override.kind == "WORKDAY":
            if override.norm_minutes <= 0 or override.norm_minutes > WORKDAY_MAX_NORM:
                raise ValidationError(
                    "Норма рабочего дня должна быть в диапазоне 1..1440 минут",
                    code="INVALID_OVERRIDE_NORM",
                )
        else:
            raise ValidationError(
                "Тип исключения должен быть WORKDAY или DAY_OFF",
                code="INVALID_OVERRIDE_KIND",
            )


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
