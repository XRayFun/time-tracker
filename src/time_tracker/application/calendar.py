"""CalendarService — недельный шаблон, исключения и перенос рабочего дня."""

from __future__ import annotations

import calendar as _calendar
from datetime import date, timedelta
from typing import Any

from ..domain.errors import ValidationError
from ..domain.models import CalendarOverride, DayRule
from ..domain.schedule import WorkSchedule
from .intervals import parse_iso_date, parse_month

MAX_NORM_MINUTES = 1440


class CalendarService:
    """Вычисленный календарь: шаблон недели + исключения конкретных дат.

    Ожидаемые методы репозитория:
      - get_override(day: date) -> CalendarOverride | None
      - put_override(override: CalendarOverride) -> CalendarOverride
      - delete_override(day: date) -> None
      - write_transaction() — nested-safe контекст менеджер
    """

    def __init__(self, repo: Any, schedule: Any | None = None) -> None:
        self._repo = repo
        self._schedule = schedule if schedule is not None else WorkSchedule()

    # --- чтение -----------------------------------------------------------

    def days(self, month: str) -> list[DayRule]:
        first, next_first = parse_month(month)
        days_in_month = _calendar.monthrange(first.year, first.month)[1]
        result: list[DayRule] = []
        for offset in range(days_in_month):
            day = first + timedelta(days=offset)
            result.append(self.day(day))
        del next_first
        return result

    def day(self, day: date | str) -> DayRule:
        day = parse_iso_date(day)
        override = self._repo.get_override(day)
        # WorkSchedule.rule_for(day, override) валидирует исключение и
        # возвращает TEMPLATE-правило при override=None.
        return self._schedule.rule_for(day, override)

    # --- мутации -----------------------------------------------------------

    def put(
        self,
        day: date | str,
        kind: str,
        norm_minutes: int,
        comment: str | None = None,
    ) -> DayRule:
        day = parse_iso_date(day)
        if kind not in ("WORKDAY", "DAY_OFF"):
            raise ValidationError(
                "kind должен быть WORKDAY или DAY_OFF",
                code="INVALID_CALENDAR_KIND",
            )
        norm_minutes = int(norm_minutes)
        if kind == "DAY_OFF":
            norm_minutes = 0
        elif norm_minutes < 1 or norm_minutes > MAX_NORM_MINUTES:
            raise ValidationError(
                f"Норма WORKDAY должна быть в диапазоне 1..{MAX_NORM_MINUTES} минут",
                code="INVALID_NORM_MINUTES",
            )
        with self._repo.write_transaction():
            override = self._repo.put_override(
                CalendarOverride(
                    date=day,
                    kind=kind,  # type: ignore[arg-type]
                    norm_minutes=norm_minutes,
                    comment=comment,
                )
            )
        return self._rule_from_override(override)

    def reset(self, day: date | str) -> None:
        day = parse_iso_date(day)
        with self._repo.write_transaction():
            self._repo.delete_override(day)

    def transfer(
        self,
        source_date: date | str,
        target_date: date | str,
        comment: str | None = None,
    ) -> tuple[DayRule, DayRule]:
        """Перенос рабочего дня в одной транзакции.

        Источник получает DAY_OFF (норма 0), цель — WORKDAY с эффективной
        нормой источника (с учётом существующего исключения источника).
        Перенос дня с нулевой нормой запрещён.
        """
        source = parse_iso_date(source_date)
        target = parse_iso_date(target_date)
        if source == target:
            raise ValidationError(
                "Исходная и целевая даты переноса совпадают",
                code="TRANSFER_SAME_DATE",
            )
        with self._repo.write_transaction():
            source_rule = self.day(source)
            if source_rule.norm_minutes <= 0:
                raise ValidationError(
                    "Нельзя переносить день с нулевой нормой",
                    code="TRANSFER_SOURCE_NORM_ZERO",
                    details={"date": source.isoformat(), "norm_minutes": 0},
                )
            source_norm = source_rule.norm_minutes
            source_rule = self.put(source, "DAY_OFF", 0, comment)
            target_rule = self.put(target, "WORKDAY", source_norm, comment)
        return source_rule, target_rule

    # --- внутреннее ---------------------------------------------------------

    def _rule_from_override(self, override: CalendarOverride) -> DayRule:
        return DayRule(
            date=override.date,
            weekday=override.date.weekday(),
            kind=override.kind,
            norm_minutes=override.norm_minutes,
            comment=override.comment,
            source="OVERRIDE",
        )
