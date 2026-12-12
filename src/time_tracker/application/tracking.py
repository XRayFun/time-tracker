"""TrackingService — единый Start/Stop, состояние и восстановление активной записи."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Protocol

from ..domain.calculator import TimeCalculator
from ..domain.errors import ConflictError, ValidationError
from ..domain.models import DayCalculation, DayRule, WorkInterval
from ..domain.schedule import WorkSchedule
from ..domain.time import MOSCOW_TZ, require_moscow_datetime

# Канонические реализации расчётного ядра из домена.
DefaultWorkSchedule = WorkSchedule


class DefaultDayCalculator:
    """Адаптер дневного расчёта к доменному TimeCalculator."""

    def __init__(self, calculator: TimeCalculator | None = None) -> None:
        self._calculator = calculator if calculator is not None else TimeCalculator()

    def day(
        self,
        day: date,
        intervals: list[WorkInterval],
        rule: DayRule,
        now: datetime,
    ) -> DayCalculation:
        calculations = self._calculator.calculate_range(day, day, list(intervals), [rule], now)
        return calculations[0]


class _ScheduleProtocol(Protocol):
    def rule_for(self, day: date) -> DayRule: ...


class _CalculatorProtocol(Protocol):
    def day(
        self, day: date, intervals: list[WorkInterval], rule: DayRule, now: datetime
    ) -> DayCalculation: ...


def require_not_future(value: datetime, now: datetime, *, field_name: str) -> datetime:
    value = require_moscow_datetime(value)
    if value > now:
        raise ValidationError(
            f"Будущие метки времени запрещены ({field_name})",
            code="FUTURE_TIME",
            details={"field": field_name},
        )
    return value


def require_end_after_start(start_at: datetime, end_at: datetime) -> None:
    if end_at <= start_at:
        raise ValidationError(
            "Окончание должно быть строго позже начала",
            code="END_NOT_AFTER_START",
        )


def intervals_overlap(a: WorkInterval, start_at: datetime, end_at: datetime | None) -> bool:
    """True, если интервал a пересекается с [start_at; end_at)."""
    other_end = end_at
    if a.end_at is None and other_end is None:
        return True
    if a.end_at is None:
        return a.start_at < other_end  # type: ignore[operator]
    if other_end is None:
        return start_at < a.end_at
    return a.start_at < other_end and start_at < a.end_at


def list_for_range(
    repo: Any,
    from_day: date,
    to_day: date,
    *,
    include_deleted: bool = False,
    installation_scoped: bool = False,
) -> list[WorkInterval]:
    """Совместимость двух вариантов репозитория.

    Ожидается ``list_for_range(date_from, date_to, *, include_deleted) ->
    list[WorkInterval]`` (SQLiteRepository); поддержан также кортежный
    вариант ``(items, total)`` с позиционными датами.
    """
    if installation_scoped:
        try:
            result = repo.list_for_range(
                date_from=from_day,
                date_to=to_day,
                include_deleted=include_deleted,
                installation_scoped=True,
            )
        except TypeError:
            # Старые repo-doubles ведут себя как одна локальная установка.
            installation_scoped = False
    if not installation_scoped:
        try:
            result = repo.list_for_range(from_day, to_day, include_deleted=include_deleted)
        except TypeError:
            result = repo.list_for_range(
                date_from=from_day,
                date_to=to_day,
                include_deleted=include_deleted,
            )
    if isinstance(result, tuple):
        return list(result[0])
    return list(result)


class TrackingService:
    """Старт/стоп учёта, состояние и итоги «сегодня».

    Активный интервал после рестарта восстанавливается из репозитория
    (get_active_interval) и никогда не закрывается автоматически.
    """

    def __init__(
        self,
        repo: Any,
        clock: Any,
        calculator: _CalculatorProtocol | None = None,
        schedule: _ScheduleProtocol | None = None,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._calculator = calculator if calculator is not None else DefaultDayCalculator()
        self._schedule = schedule if schedule is not None else DefaultWorkSchedule()

    # --- состояние -------------------------------------------------------

    def state(self) -> dict[str, Any]:
        now = require_moscow_datetime(self._clock.now())
        active = self._repo.get_active_interval()
        today: date = now.date()
        items = list_for_range(self._repo, today, today, include_deleted=False)
        get_override = getattr(self._repo, "get_override", None)
        override = get_override(today) if get_override is not None else None
        if override is not None:
            try:
                rule = self._schedule.rule_for(today, override)
            except TypeError:
                # Пользовательские schedule-адаптеры могут сами учитывать override.
                rule = self._schedule.rule_for(today)
        else:
            rule = self._schedule.rule_for(today)
        today_calc = self._calculator.day(today, items, rule, now)
        return {
            "active": active is not None,
            "active_interval": active,
            "today": today_calc,
            "server_time": now,
        }

    # --- Start / Stop / Toggle -------------------------------------------

    def start(self, start_at: datetime | None = None) -> WorkInterval:
        now = require_moscow_datetime(self._clock.now())
        start = require_moscow_datetime(start_at) if start_at is not None else now
        start = require_not_future(start, now, field_name="start_at")
        if self._repo.get_active_interval() is not None:
            raise ConflictError(
                "Активный интервал уже существует",
                code="ACTIVE_INTERVAL_EXISTS",
            )
        with self._repo.write_transaction():
            return self._repo.start_interval(start, now)

    def stop(self, end_at: datetime | None = None) -> WorkInterval:
        now = require_moscow_datetime(self._clock.now())
        active = self._repo.get_active_interval()
        if active is None:
            raise ConflictError(
                "Нет активного интервала",
                code="NO_ACTIVE_INTERVAL",
            )
        end = require_moscow_datetime(end_at) if end_at is not None else now
        end = require_not_future(end, now, field_name="end_at")
        require_end_after_start(active.start_at, end)
        with self._repo.write_transaction():
            return self._repo.stop_interval(end, now)

    def toggle(self, at: datetime | None = None) -> tuple[str, WorkInterval]:
        if self._repo.get_active_interval() is not None:
            return "stopped", self.stop(at)
        return "started", self.start(at)
