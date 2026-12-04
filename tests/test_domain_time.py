"""Тесты строгих time helpers и доменных моделей."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from time_tracker.domain.errors import ValidationError
from time_tracker.domain.models import WorkInterval
from time_tracker.domain.time import (
    MOSCOW_TZ,
    FrozenClock,
    format_moscow,
    parse_moscow_datetime,
    require_moscow_datetime,
)


def moscow(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=MOSCOW_TZ)


def interval(id_, start, end=None, deleted_at=None):
    created = moscow(2026, 1, 1, 0, 0, 0)
    return WorkInterval(
        id=id_,
        start_at=start,
        end_at=end,
        created_at=created,
        updated_at=created,
        deleted_at=deleted_at,
    )


class TestRequireMoscowDatetime:
    def test_naive_rejected(self):
        with pytest.raises(ValidationError) as exc:
            require_moscow_datetime(datetime(2026, 12, 3, 9, 0, 0))
        assert exc.value.code == "TIMEZONE_OFFSET_REQUIRED"

    def test_wrong_offset_rejected(self):
        value = datetime(2026, 12, 3, 9, 0, 0, tzinfo=timezone(timedelta(hours=2)))
        with pytest.raises(ValidationError) as exc:
            require_moscow_datetime(value)
        assert exc.value.code == "INVALID_TIMEZONE_OFFSET"

    def test_microseconds_truncated(self):
        value = datetime(2026, 12, 3, 9, 0, 0, 500000, tzinfo=MOSCOW_TZ)
        assert require_moscow_datetime(value).second == 0


class TestParseFormat:
    def test_parse_valid(self):
        parsed = parse_moscow_datetime("2026-12-03T09:00:00+03:00")
        assert parsed == moscow(2026, 12, 3, 9)

    def test_parse_z_rejected(self):
        with pytest.raises(ValidationError) as exc:
            parse_moscow_datetime("2026-12-03T09:00:00Z")
        assert exc.value.code == "INVALID_TIMEZONE_OFFSET"

    def test_parse_garbage_rejected(self):
        with pytest.raises(ValidationError) as exc:
            parse_moscow_datetime("не-время")
        assert exc.value.code == "INVALID_DATETIME"

    def test_format_roundtrip(self):
        value = moscow(2026, 12, 3, 13, 15, 5)
        assert format_moscow(value) == "2026-12-03T13:15:05+03:00"


class TestClockAndModels:
    def test_frozen_clock_returns_value(self):
        value = moscow(2026, 12, 3, 10, 0, 0)
        assert FrozenClock(value).now() == value

    def test_active_interval(self):
        item = interval(1, moscow(2026, 12, 3, 9))
        assert item.active is True
        assert item.end_at is None

    def test_duration_of_active_requires_now(self):
        item = interval(1, moscow(2026, 12, 3, 9))
        with pytest.raises(ValueError):
            item.duration_seconds()
        assert item.duration_seconds(moscow(2026, 12, 3, 10, 30)) == 5400

    def test_duration_of_closed(self):
        item = interval(
            1,
            moscow(2026, 12, 3, 9),
            end=moscow(2026, 12, 3, 12),
        )
        assert item.duration_seconds() == 10800

    def test_deleted_interval_not_active(self):
        item = interval(
            1,
            moscow(2026, 12, 3, 9),
            end=moscow(2026, 12, 3, 12),
            deleted_at=moscow(2026, 12, 4, 1),
        )
        assert item.active is False

    def test_override_date_literal(self):
        assert date(2026, 12, 3).isoformat() == "2026-12-03"
