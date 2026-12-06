"""Тесты модели профиля настроек (domain/settings.py): только чтение."""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from time_tracker.domain.errors import ValidationError
from time_tracker.domain.schedule import WEEKLY_NORM_MINUTES
from time_tracker.domain.settings import DefaultSchedule, DefaultSettingsEnvelope

MOSCOW = ZoneInfo("Europe/Moscow")


def test_default_schedule_matches_legacy_norms() -> None:
    schedule = DefaultSchedule.default()
    assert schedule.work_start == time(9, 0)
    assert schedule.work_end == time(18, 0)
    assert schedule.lunch_start == time(13, 0)
    assert schedule.lunch_end == time(14, 0)
    norms = tuple(day.norm_minutes for day in schedule.days)
    assert norms == (480, 480, 480, 480, 405, 0, 0)
    assert norms == WEEKLY_NORM_MINUTES
    kinds = [day.kind for day in schedule.days]
    assert kinds == ["WORKDAY"] * 5 + ["DAY_OFF"] * 2


def test_default_schedule_roundtrip() -> None:
    schedule = DefaultSchedule.default()
    restored = DefaultSchedule.from_dict(schedule.to_dict())
    assert restored == schedule


def test_envelope_rejects_version_below_one() -> None:
    with pytest.raises(ValidationError):
        DefaultSettingsEnvelope(
            schedule=DefaultSchedule.default(),
            version=0,
            updated_at=datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW),
        )


def test_envelope_requires_moscow_offset() -> None:
    with pytest.raises(ValidationError):
        DefaultSettingsEnvelope(
            schedule=DefaultSchedule.default(),
            version=1,
            updated_at=datetime(2026, 12, 3, 12, 0, 0),
        )


def test_invalid_days_rejected() -> None:
    payload = DefaultSchedule.default().to_dict()
    payload["days"] = payload["days"][:6]
    with pytest.raises(ValidationError):
        DefaultSchedule.from_dict(payload)


def test_day_off_nonzero_norm_rejected() -> None:
    with pytest.raises(ValidationError):
        DefaultSchedule.default().days[5].__class__(weekday=5, kind="DAY_OFF", norm_minutes=120)
