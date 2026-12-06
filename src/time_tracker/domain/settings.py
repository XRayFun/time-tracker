"""Единый редактируемый профиль норм, рабочего времени и обеда.

Объект содержит только пользовательские настройки, без runtime-автозапуска
и без миграции существующих интервалов. Его JSON-форма является контрактом
с SQLite, REST API, GUI и Sheets-импортёром.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Literal

from .errors import ValidationError
from .time import require_moscow_datetime

DayKind = Literal["WORKDAY", "DAY_OFF"]


def parse_wall_time(value: str | time, *, field: str) -> time:
    if isinstance(value, time):
        return value.replace(microsecond=0)
    if not isinstance(value, str):
        raise ValidationError(f"{field}: ожидается время ЧЧ:ММ:СС", code="INVALID_PROFILE_TIME")
    parts = value.strip().split(":")
    try:
        if len(parts) == 2:
            hour, minute = map(int, parts)
            return time(hour, minute)
        if len(parts) == 3:
            hour, minute, second = map(int, parts)
            return time(hour, minute, second)
    except ValueError:
        pass
    raise ValidationError(f"{field}: некорректное время {value!r}", code="INVALID_PROFILE_TIME")


def format_wall_time(value: time) -> str:
    return value.strftime("%H:%M:%S")


@dataclass(frozen=True, slots=True)
class WeekdayDefault:
    weekday: int
    kind: DayKind
    norm_minutes: int

    def __post_init__(self) -> None:
        if not 0 <= self.weekday <= 6:
            raise ValidationError("weekday должен быть 0..6", code="INVALID_PROFILE_WEEKDAY")
        if self.kind == "DAY_OFF":
            if self.norm_minutes != 0:
                raise ValidationError(
                    "Для DAY_OFF норма должна быть 0", code="INVALID_PROFILE_NORM"
                )
        elif self.kind == "WORKDAY":
            if not 1 <= self.norm_minutes <= 1440:
                raise ValidationError(
                    "Норма рабочего дня должна быть 1..1440 минут",
                    code="INVALID_PROFILE_NORM",
                )
        else:
            raise ValidationError("kind должен быть WORKDAY или DAY_OFF", code="INVALID_PROFILE_KIND")

    def to_dict(self) -> dict[str, Any]:
        return {"weekday": self.weekday, "kind": self.kind, "norm_minutes": self.norm_minutes}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "WeekdayDefault":
        if not isinstance(value, dict):
            raise ValidationError("Каждый день должен быть объектом", code="INVALID_PROFILE")
        try:
            weekday = int(value["weekday"])
            kind = value["kind"]
            norm_minutes = int(value["norm_minutes"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("Некорректный профиль дня недели", code="INVALID_PROFILE") from exc
        if isinstance(value["norm_minutes"], bool):
            raise ValidationError("Норма дня должна быть целым числом", code="INVALID_PROFILE_NORM")
        return cls(weekday=weekday, kind=kind, norm_minutes=norm_minutes)


@dataclass(frozen=True, slots=True)
class DefaultSchedule:
    work_start: time
    work_end: time
    lunch_start: time
    lunch_end: time
    days: tuple[WeekdayDefault, ...]
    start_minimized: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.start_minimized, bool):
            raise ValidationError(
                "start_minimized должен быть Boolean", code="INVALID_START_MINIMIZED"
            )
        for field in ("work_start", "work_end", "lunch_start", "lunch_end"):
            object.__setattr__(self, field, parse_wall_time(getattr(self, field), field=field))
        if self.work_start == self.work_end:
            raise ValidationError("Рабочий день не может быть нулевым", code="INVALID_WORKDAY_TIME")
        if self.lunch_start >= self.lunch_end:
            raise ValidationError(
                "Обед должен заканчиваться позже начала в пределах одних суток",
                code="INVALID_LUNCH_TIME",
            )
        ordered = tuple(sorted(self.days, key=lambda item: item.weekday))
        if len(ordered) != 7 or tuple(day.weekday for day in ordered) != tuple(range(7)):
            raise ValidationError(
                "Профиль должен содержать ровно 7 разных дней недели",
                code="INVALID_PROFILE_DAYS",
            )
        object.__setattr__(self, "days", ordered)

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_start": format_wall_time(self.work_start),
            "work_end": format_wall_time(self.work_end),
            "lunch_start": format_wall_time(self.lunch_start),
            "lunch_end": format_wall_time(self.lunch_end),
            "start_minimized": self.start_minimized,
            "days": [day.to_dict() for day in self.days],
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "DefaultSchedule":
        if not isinstance(value, dict):
            raise ValidationError("Профиль должен быть объектом", code="INVALID_PROFILE")
        try:
            days = tuple(
                WeekdayDefault.from_dict(day)
                for day in value.get("days", [])
            )
        except TypeError as exc:
            raise ValidationError("days должен быть списком из 7 дней", code="INVALID_PROFILE_DAYS") from exc
        return cls(
            work_start=parse_wall_time(value.get("work_start", ""), field="work_start"),
            work_end=parse_wall_time(value.get("work_end", ""), field="work_end"),
            lunch_start=parse_wall_time(value.get("lunch_start", ""), field="lunch_start"),
            lunch_end=parse_wall_time(value.get("lunch_end", ""), field="lunch_end"),
            days=days,
            start_minimized=value.get("start_minimized", True),
        )

    @classmethod
    def default(cls) -> "DefaultSchedule":
        norms = (480, 480, 480, 480, 405, 0, 0)
        return cls(
            work_start=time(9),
            work_end=time(18),
            lunch_start=time(13),
            lunch_end=time(14),
            days=tuple(
                WeekdayDefault(
                    weekday=weekday,
                    kind="WORKDAY" if norm else "DAY_OFF",
                    norm_minutes=norm,
                )
                for weekday, norm in enumerate(norms)
            ),
        )


@dataclass(frozen=True, slots=True)
class DefaultSettingsEnvelope:
    schedule: DefaultSchedule
    version: int
    updated_at: datetime

    def __post_init__(self) -> None:
        if self.version < 1:
            raise ValidationError("Версия настроек должна быть >= 1", code="INVALID_SETTINGS_VERSION")
        object.__setattr__(self, "updated_at", require_moscow_datetime(self.updated_at))

    def to_dict(self) -> dict[str, Any]:
        from .time import format_moscow

        return {
            "version": self.version,
            "updated_at": format_moscow(self.updated_at),
            "schedule": self.schedule.to_dict(),
        }
