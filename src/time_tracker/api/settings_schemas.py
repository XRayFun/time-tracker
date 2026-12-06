"""Pydantic-схемы единого профиля настроек (GET/PUT /api/v1/settings/defaults).

Контракт JSON повторяет DefaultSchedule.to_dict()/Envelope.to_dict() из
time_tracker.domain.settings: версия, штамп updated_at и недельный шаблон
из ровно 7 дней. Финальная авторитетная валидация (порядок времён, нормы,
 набор дней) выполняется доменной моделью DefaultSchedule.from_dict.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, model_validator

_WALL_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")


def _check_wall_time(value: str) -> str:
    if not _WALL_TIME_RE.match(value.strip()):
        raise ValueError("Время должно быть в формате ЧЧ:ММ[:СС]")
    return value


WallTime = Annotated[str, AfterValidator(_check_wall_time)]


class WeekdayDefaultIn(BaseModel):
    weekday: int = Field(ge=0, le=6, strict=True)
    kind: Literal["WORKDAY", "DAY_OFF"]
    norm_minutes: int = Field(ge=0, le=1440, strict=True)


class DefaultScheduleIn(BaseModel):
    work_start: WallTime
    work_end: WallTime
    lunch_start: WallTime
    lunch_end: WallTime
    days: list[WeekdayDefaultIn]
    start_minimized: bool = True

    @model_validator(mode="after")
    def _require_seven_days(self) -> "DefaultScheduleIn":
        weekdays = [day.weekday for day in self.days]
        if sorted(weekdays) != list(range(7)):
            raise ValueError("Профиль должен содержать ровно 7 разных дней недели (0..6)")
        return self


class SettingsPutBody(BaseModel):
    version: int = Field(ge=1, strict=True)
    schedule: DefaultScheduleIn


class WeekdayDefaultOut(BaseModel):
    weekday: int
    kind: str
    norm_minutes: int


class DefaultScheduleOut(BaseModel):
    work_start: str
    work_end: str
    lunch_start: str
    lunch_end: str
    days: list[WeekdayDefaultOut]
    start_minimized: bool = True


class DefaultSettingsEnvelopeOut(BaseModel):
    version: int
    updated_at: str
    schedule: DefaultScheduleOut
