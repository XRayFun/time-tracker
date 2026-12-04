from __future__ import annotations

import pytest

from time_tracker.application.intervals import IntervalService
from time_tracker.domain.time import FrozenClock, parse_moscow_datetime
from time_tracker.storage.repository import SQLiteRepository


@pytest.mark.integration
def test_month_active_filter_total_matches_filtered_items(tmp_path) -> None:
    clock = FrozenClock(parse_moscow_datetime("2026-12-03T12:00:00+03:00"))
    repository = SQLiteRepository(tmp_path / "filters.db", now=clock.now)
    repository.initialize()
    try:
        repository.create_interval(
            parse_moscow_datetime("2026-12-03T08:00:00+03:00"),
            parse_moscow_datetime("2026-12-03T09:00:00+03:00"),
            clock.now(),
        )
        repository.start_interval(parse_moscow_datetime("2026-12-03T10:00:00+03:00"), clock.now())
        service = IntervalService(repository, clock)
        result = service.list(month="2026-12", active=True)
        assert result["total"] == 1
        assert len(result["items"]) == 1
        assert result["items"][0].active is True
    finally:
        repository.close()
