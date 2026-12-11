"""Общие доменные модели, независимые от GUI, API и SQLite."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

from .time import require_moscow_datetime

OverrideKind = Literal["WORKDAY", "DAY_OFF"]
RuleSource = Literal["TEMPLATE", "OVERRIDE"]
INTERVAL_COMMENT_MAX_LENGTH = 500


@dataclass(frozen=True, slots=True)
class WorkInterval:
    id: int
    start_at: datetime
    end_at: datetime | None
    created_at: datetime
    updated_at: datetime
    version: int = 1
    deleted_at: datetime | None = None
    comment: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "start_at", require_moscow_datetime(self.start_at))
        object.__setattr__(self, "created_at", require_moscow_datetime(self.created_at))
        object.__setattr__(self, "updated_at", require_moscow_datetime(self.updated_at))
        if self.end_at is not None:
            object.__setattr__(self, "end_at", require_moscow_datetime(self.end_at))
        if self.deleted_at is not None:
            object.__setattr__(self, "deleted_at", require_moscow_datetime(self.deleted_at))

    @property
    def active(self) -> bool:
        return self.end_at is None and self.deleted_at is None

    def duration_seconds(self, now: datetime | None = None) -> int:
        end = self.end_at
        if end is None:
            if now is None:
                raise ValueError("Для активного интервала требуется момент отсечения")
            end = require_moscow_datetime(now)
        return max(0, int((end - self.start_at).total_seconds()))


@dataclass(frozen=True, slots=True)
class CalendarOverride:
    date: date
    kind: OverrideKind
    norm_minutes: int
    comment: str | None = None


@dataclass(frozen=True, slots=True)
class DayRule:
    date: date
    weekday: int
    kind: OverrideKind
    norm_minutes: int
    comment: str | None
    source: RuleSource


@dataclass(frozen=True, slots=True)
class DayCalculation:
    date: date
    rule: DayRule
    worked_seconds: int = 0
    norm_seconds: int = 0
    overtime_seconds: int = 0
    shortfall_seconds: int = 0
    interval_ids: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class MonthCalculation:
    month: str
    generated_at: datetime
    days: list[DayCalculation]
    intervals: list[WorkInterval]
    worked_seconds: int
    norm_seconds: int
    overtime_seconds: int
    shortfall_seconds: int
    balance_seconds: int
    days_with_records: int
    interval_count: int
    interim: bool
    include_active: bool
    excluded_active_interval_ids: list[int] = field(default_factory=list)

    @property
    def boundary_interval_ids(self) -> list[int]:
        result: list[int] = []
        for interval in self.intervals:
            if interval.end_at is not None and interval.start_at.date() != interval.end_at.date():
                result.append(interval.id)
            elif interval.end_at is None and any(
                interval.id in day.interval_ids and day.date != interval.start_at.date()
                for day in self.days
            ):
                result.append(interval.id)
        return result
