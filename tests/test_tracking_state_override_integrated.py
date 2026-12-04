from __future__ import annotations

from datetime import date

import pytest

from time_tracker.application.tracking import TrackingService
from time_tracker.domain.models import CalendarOverride
from time_tracker.domain.time import FrozenClock, parse_moscow_datetime
from time_tracker.storage.repository import SQLiteRepository


@pytest.mark.integration
def test_tracking_state_uses_calendar_override_today(tmp_path) -> None:
    clock = FrozenClock(parse_moscow_datetime("2026-12-07T12:00:00+03:00"))
    repository = SQLiteRepository(tmp_path / "state.db", now=clock.now)
    repository.initialize()
    try:
        repository.put_override(CalendarOverride(date=date(2026, 12, 7), kind="DAY_OFF", norm_minutes=0))
        repository.create_interval(
            parse_moscow_datetime("2026-12-07T09:00:00+03:00"),
            parse_moscow_datetime("2026-12-07T10:00:00+03:00"),
            clock.now(),
        )
        state = TrackingService(repository, clock).state()
        assert state["today"].rule.source == "OVERRIDE"
        assert state["today"].norm_seconds == 0
        assert state["today"].worked_seconds == 3600
        assert state["today"].overtime_seconds == 3600
        assert state["today"].shortfall_seconds == 0
    finally:
        repository.close()
