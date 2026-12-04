"""Единая модель московского времени и источники часов."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from .errors import ValidationError

TIMEZONE_NAME = "Europe/Moscow"
MOSCOW_TZ = ZoneInfo(TIMEZONE_NAME)
MOSCOW_OFFSET = timedelta(hours=3)
DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S+03:00"


def require_moscow_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError("Время должно содержать явное смещение +03:00", code="TIMEZONE_OFFSET_REQUIRED")
    if value.utcoffset() != MOSCOW_OFFSET:
        raise ValidationError("Поддерживается только московское смещение +03:00", code="INVALID_TIMEZONE_OFFSET")
    return value.astimezone(MOSCOW_TZ).replace(microsecond=0)


def parse_moscow_datetime(value: str) -> datetime:
    if value.endswith(("Z", "z")):
        raise ValidationError("Формат Z не поддерживается; используйте +03:00", code="INVALID_TIMEZONE_OFFSET")
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Некорректная метка времени", code="INVALID_DATETIME") from exc
    return require_moscow_datetime(parsed)


def format_moscow(value: datetime) -> str:
    return require_moscow_datetime(value).strftime(DATETIME_FORMAT)


def moscow_now() -> datetime:
    return datetime.now(tz=MOSCOW_TZ).replace(microsecond=0)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return moscow_now()


@dataclass(frozen=True)
class FrozenClock:
    value: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", require_moscow_datetime(self.value))

    def now(self) -> datetime:
        return self.value
