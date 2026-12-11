"""Тесты TrackingService: Start/Stop/Toggle, состояние, восстановление активной записи."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import pytest

from time_tracker.application.tracking import (
    DefaultDayCalculator,
    DefaultWorkSchedule,
    TrackingService,
)
from time_tracker.domain.errors import ConflictError, ValidationError
from time_tracker.domain.models import CalendarOverride, WorkInterval
from time_tracker.domain.time import MOSCOW_TZ, FrozenClock

MSK = timezone(timedelta(hours=3))


def msk(*args: int) -> datetime:
    return datetime(*args, tzinfo=MSK)


class MutableClock:
    """Часы с изменяемым значением для пошаговых сценариев."""

    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class FakeRepository:
    """In-memory реализация согласованного интерфейса SQLiteRepository."""

    def __init__(self) -> None:
        self._intervals: list[WorkInterval] = []
        self._next_id = 1
        self._overrides: dict[date, CalendarOverride] = {}

    def write_transaction(self) -> Any:
        return self._transaction()

    @contextmanager
    def _transaction(self) -> Any:
        """Транзакция с откатом: атомарность мутаций внутри блока."""
        intervals_snapshot = list(self._intervals)
        overrides_snapshot = dict(self._overrides)
        next_id_snapshot = self._next_id
        try:
            yield self
        except BaseException:
            self._intervals = intervals_snapshot
            self._overrides = overrides_snapshot
            self._next_id = next_id_snapshot
            raise

    # --- интервалы ---

    def _active(self) -> WorkInterval | None:
        for item in self._intervals:
            if item.active:
                return item
        return None

    def start_interval(self, start_at: datetime, created_at: datetime) -> WorkInterval:
        if self._active() is not None:
            raise ConflictError("Активный интервал уже существует", code="ACTIVE_INTERVAL_EXISTS")
        item = WorkInterval(
            id=self._next_id,
            start_at=start_at,
            end_at=None,
            created_at=created_at,
            updated_at=created_at,
        )
        self._next_id += 1
        self._intervals.append(item)
        return item

    def stop_interval(self, end_at: datetime, updated_at: datetime) -> WorkInterval:
        active = self._active()
        if active is None:
            raise ConflictError("Нет активного интервала", code="NO_ACTIVE_INTERVAL")
        return self.update_interval(
            active.id,
            start_at=active.start_at,
            end_at=end_at,
            expected_version=active.version,
            updated_at=updated_at,
            comment=active.comment,
        )

    def get_active_interval(self) -> WorkInterval | None:
        return self._active()

    def create_interval(
        self,
        start_at: datetime,
        end_at: datetime,
        created_at: datetime,
        *,
        comment: str | None = None,
    ) -> WorkInterval:
        item = WorkInterval(
            id=self._next_id,
            start_at=start_at,
            end_at=end_at,
            created_at=created_at,
            updated_at=created_at,
            comment=comment,
        )
        self._next_id += 1
        self._intervals.append(item)
        return item

    def get_interval(self, interval_id: int) -> WorkInterval | None:
        for item in self._intervals:
            if item.id == interval_id:
                return item
        return None

    def list_intervals(
        self,
        *,
        active: bool | None = None,
        include_deleted: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[WorkInterval], int]:
        items = [i for i in self._intervals if include_deleted or not i.deleted_at]
        if active is not None:
            items = [i for i in items if i.active == active]
        items.sort(key=lambda i: (i.start_at, i.id), reverse=True)
        total = len(items)
        return items[offset : offset + limit], total

    def list_for_range(
        self,
        from_day: date,
        to_day: date,
        *,
        include_deleted: bool = False,
    ) -> tuple[list[WorkInterval], int]:
        range_start = datetime.combine(from_day, time.min, tzinfo=MOSCOW_TZ)
        range_end = range_start + timedelta(days=(to_day - from_day).days + 1)
        items = []
        for item in self._intervals:
            if not include_deleted and item.deleted_at:
                continue
            end = item.end_at or range_end
            if item.start_at < range_end and end > range_start:
                items.append(item)
        items.sort(key=lambda i: (i.start_at, i.id), reverse=True)
        return items, len(items)

    def update_interval(
        self,
        interval_id: int,
        *,
        start_at: datetime,
        end_at: datetime | None,
        expected_version: int,
        updated_at: datetime,
        comment: str | None = None,
    ) -> WorkInterval:
        item = self.get_interval(interval_id)
        assert item is not None
        if item.version != expected_version:
            raise ConflictError(
                "Конфликт версии записи",
                code="VERSION_CONFLICT",
            )
        if end_at is None:
            for other in self._intervals:
                if other.id != item.id and other.active:
                    raise ConflictError(
                        "Активный интервал уже существует",
                        code="ACTIVE_INTERVAL_EXISTS",
                    )
        updated = WorkInterval(
            id=item.id,
            start_at=start_at,
            end_at=end_at,
            created_at=item.created_at,
            updated_at=updated_at,
            version=item.version + 1,
            deleted_at=item.deleted_at,
            comment=comment,
        )
        self._intervals[self._intervals.index(item)] = updated
        return updated

    def delete_interval(self, interval_id: int, deleted_at: datetime) -> WorkInterval:
        item = self.get_interval(interval_id)
        assert item is not None
        updated = WorkInterval(
            id=item.id,
            start_at=item.start_at,
            end_at=item.end_at,
            created_at=item.created_at,
            updated_at=deleted_at,
            version=item.version + 1,
            deleted_at=deleted_at,
            comment=item.comment,
        )
        self._intervals[self._intervals.index(item)] = updated
        return updated

    def restore_interval(self, interval_id: int, updated_at: datetime) -> WorkInterval:
        item = self.get_interval(interval_id)
        assert item is not None
        if item.end_at is None and self._active() is not None:
            raise ConflictError(
                "Активный интервал уже существует",
                code="ACTIVE_INTERVAL_EXISTS",
            )
        updated = WorkInterval(
            id=item.id,
            start_at=item.start_at,
            end_at=item.end_at,
            created_at=item.created_at,
            updated_at=updated_at,
            version=item.version + 1,
            deleted_at=None,
            comment=item.comment,
        )
        self._intervals[self._intervals.index(item)] = updated
        return updated

    # --- календарь ---

    def get_override(self, day: date) -> CalendarOverride | None:
        return self._overrides.get(day)

    def put_override(self, override: CalendarOverride) -> CalendarOverride:
        self._overrides[override.date] = override
        return override

    def delete_override(self, day: date) -> None:
        self._overrides.pop(day, None)


# ---------------------------------------------------------------- state ---


def test_state_empty_day_monday_norm_480() -> None:
    repo = FakeRepository()
    service = TrackingService(repo, FrozenClock(msk(2026, 12, 7, 9, 0, 0)))  # понедельник
    state = service.state()
    assert state["active"] is False
    assert state["active_interval"] is None
    assert state["server_time"] == msk(2026, 12, 7, 9, 0, 0)
    today = state["today"]
    assert today.worked_seconds == 0
    assert today.norm_seconds == 480 * 60
    assert today.shortfall_seconds == 480 * 60
    assert today.overtime_seconds == 0


def test_start_stop_cycle_and_state() -> None:
    clock = MutableClock(msk(2026, 12, 7, 9, 0, 0))
    repo = FakeRepository()
    service = TrackingService(repo, clock)

    started = service.start()
    assert started.active is True
    state = service.state()
    assert state["active"] is True
    assert state["active_interval"].id == started.id

    clock.value = msk(2026, 12, 7, 13, 0, 0)
    stopped = service.stop()
    assert stopped.end_at == msk(2026, 12, 7, 13, 0, 0)
    assert stopped.active is False
    today = service.state()["today"]
    assert today.worked_seconds == 4 * 3600
    assert today.interval_ids == [started.id]


def test_start_explicit_time_and_active_conflict() -> None:
    repo = FakeRepository()
    service = TrackingService(repo, FrozenClock(msk(2026, 12, 7, 12, 0, 0)))
    service.start(msk(2026, 12, 7, 9, 0, 0))
    with pytest.raises(ConflictError) as exc:
        service.start()
    assert exc.value.code == "ACTIVE_INTERVAL_EXISTS"


def test_stop_without_active_conflict() -> None:
    service = TrackingService(FakeRepository(), FrozenClock(msk(2026, 12, 7, 12, 0, 0)))
    with pytest.raises(ConflictError) as exc:
        service.stop()
    assert exc.value.code == "NO_ACTIVE_INTERVAL"


def test_future_start_rejected() -> None:
    service = TrackingService(FakeRepository(), FrozenClock(msk(2026, 12, 7, 12, 0, 0)))
    with pytest.raises(ValidationError) as exc:
        service.start(msk(2026, 12, 7, 12, 0, 1))
    assert exc.value.code == "FUTURE_TIME"


def test_future_stop_rejected() -> None:
    clock = MutableClock(msk(2026, 12, 7, 12, 0, 0))
    repo = FakeRepository()
    service = TrackingService(repo, clock)
    service.start()
    clock.value = msk(2026, 12, 7, 11, 0, 0)  # время откатилось назад
    with pytest.raises(ValidationError) as exc:
        service.stop(msk(2026, 12, 7, 13, 0, 0))
    assert exc.value.code == "FUTURE_TIME"


def test_stop_before_start_rejected() -> None:
    clock = MutableClock(msk(2026, 12, 7, 12, 0, 0))
    repo = FakeRepository()
    service = TrackingService(repo, clock)
    service.start()
    clock.value = msk(2026, 12, 7, 11, 0, 0)
    with pytest.raises(ValidationError) as exc:
        service.stop()
    assert exc.value.code == "END_NOT_AFTER_START"


def test_toggle_starts_and_stops() -> None:
    clock = MutableClock(msk(2026, 12, 7, 9, 0, 0))
    repo = FakeRepository()
    service = TrackingService(repo, clock)

    action, interval = service.toggle()
    assert action == "started"
    assert interval.active is True

    clock.value = msk(2026, 12, 7, 10, 0, 0)
    action, interval = service.toggle()
    assert action == "stopped"
    assert interval.end_at == msk(2026, 12, 7, 10, 0, 0)

    action, interval = service.toggle()
    assert action == "started"
    assert interval.id != 1


# ----------------------------------------------- восстановление и сегодня ---


def test_active_restored_after_restart_and_not_autoclosed() -> None:
    clock = MutableClock(msk(2026, 12, 7, 9, 0, 0))
    repo = FakeRepository()
    TrackingService(repo, clock).start(msk(2026, 12, 7, 9, 0, 0))

    # «Рестарт»: новый сервис и сдвинутые часы поверх того же репозитория.
    clock = MutableClock(msk(2026, 12, 7, 17, 0, 0))
    restored = TrackingService(repo, clock)
    state = restored.state()
    assert state["active"] is True
    assert state["active_interval"].start_at == msk(2026, 12, 7, 9, 0, 0)
    assert state["today"].worked_seconds == 8 * 3600
    # Никакой автозакрытие: запись по-прежнему активна.
    assert repo.get_active_interval() is not None


def test_active_interval_across_midnight_counts_since_midnight() -> None:
    clock = MutableClock(msk(2026, 12, 7, 23, 0, 0))
    repo = FakeRepository()
    service = TrackingService(repo, clock)
    service.start()  # 23:00

    clock.value = msk(2026, 12, 8, 1, 0, 0)
    state = service.state()
    assert state["active"] is True
    # Сутки 08.12: только 1 час с полуночи.
    assert state["today"].worked_seconds == 3600
    assert state["today"].date == date(2026, 12, 8)


def test_injected_calculator_and_schedule_are_used() -> None:
    class StubCalculator:
        def __init__(self) -> None:
            self.calls: list[tuple[date, list[int]]] = []

        def day(self, day, intervals, rule, now):
            self.calls.append((day, [i.id for i in intervals]))
            from time_tracker.domain.models import DayCalculation

            return DayCalculation(date=day, rule=rule)

    class StubSchedule:
        def rule_for(self, day):
            from time_tracker.domain.models import DayRule

            return DayRule(
                date=day,
                weekday=day.weekday(),
                kind="DAY_OFF",
                norm_minutes=0,
                comment="stub",
                source="TEMPLATE",
            )

    repo = FakeRepository()
    calculator = StubCalculator()
    schedule = StubSchedule()
    clock = MutableClock(msk(2026, 12, 7, 9, 0, 0))
    service = TrackingService(repo, clock, calculator=calculator, schedule=schedule)
    service.start()

    today = service.state()["today"]
    assert today.rule.source == "TEMPLATE"
    assert today.rule.comment == "stub"
    assert calculator.calls[-1][0] == date(2026, 12, 7)
    assert len(calculator.calls[-1][1]) == 1


def test_defaults_match_template_norms() -> None:
    schedule = DefaultWorkSchedule()
    assert schedule.rule_for(date(2026, 12, 7)).norm_minutes == 480  # пн
    assert schedule.rule_for(date(2026, 12, 11)).norm_minutes == 405  # пт
    assert schedule.rule_for(date(2026, 12, 12)).norm_minutes == 0  # сб
    assert schedule.rule_for(date(2026, 12, 13)).kind == "DAY_OFF"  # вс


def test_default_calculator_splits_several_intervals_per_day() -> None:
    repo = FakeRepository()
    clock = MutableClock(msk(2026, 12, 7, 0, 0, 0))
    service = TrackingService(repo, clock)
    repo.create_interval(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0), clock.now())
    repo.create_interval(msk(2026, 12, 7, 13, 0, 0), msk(2026, 12, 7, 18, 0, 0), clock.now())
    today = service.state()["today"]
    assert today.worked_seconds == 8 * 3600
    assert today.norm_seconds == 480 * 60
    assert today.overtime_seconds == 0
    assert today.shortfall_seconds == 0
    assert sorted(today.interval_ids) == [1, 2]


# ------------------------------------------------- интеграция с SQLite ---

sqlite_repository: Any | None
try:  # pragma: no cover - зависит от параллельной реализации хранилища
    from time_tracker.storage.repository import SQLiteRepository as _SQLiteRepository
except Exception:  # noqa: BLE001
    _SQLiteRepository = None


@pytest.mark.integration
@pytest.mark.skipif(_SQLiteRepository is None, reason="SQLiteRepository появится параллельно")
def test_sqlite_repository_integration(tmp_path: Any) -> None:  # pragma: no cover
    clock = MutableClock(msk(2026, 12, 7, 9, 0, 0))
    repo = _SQLiteRepository(tmp_path / "test.db", clock.now)
    repo.initialize()
    try:
        service = TrackingService(repo, clock)
        started = service.start()
        assert started.active is True
        clock.value = msk(2026, 12, 7, 12, 0, 0)
        stopped = service.stop()
        assert stopped.end_at == msk(2026, 12, 7, 12, 0, 0)
        state = service.state()
        assert state["active"] is False
        assert state["today"].worked_seconds == 3 * 3600
    finally:
        repo.close()
