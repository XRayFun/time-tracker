"""Тесты CalendarService: шаблон, исключения, перенос рабочего дня."""

from __future__ import annotations

from datetime import date

import pytest

from test_tracking_service import FakeRepository, MutableClock, msk

from time_tracker.application.calendar import CalendarService
from time_tracker.domain.errors import ValidationError
from time_tracker.domain.time import FrozenClock


def make_service() -> tuple[CalendarService, FakeRepository]:
    repo = FakeRepository()
    return CalendarService(repo), repo


# ---------------------------------------------------------------- шаблон ---


def test_template_rules_monday_and_friday() -> None:
    service, _repo = make_service()
    monday = service.day("2026-12-07")
    assert monday.kind == "WORKDAY"
    assert monday.norm_minutes == 480
    assert monday.source == "TEMPLATE"
    friday = service.day(date(2026, 12, 11))
    assert friday.norm_minutes == 405


def test_template_weekend_is_day_off() -> None:
    service, _repo = make_service()
    saturday = service.day("2026-12-12")
    sunday = service.day("2026-12-13")
    assert saturday.kind == "DAY_OFF" and saturday.norm_minutes == 0
    assert sunday.kind == "DAY_OFF" and sunday.norm_minutes == 0


def test_days_month_full_and_mixed() -> None:
    service, repo = make_service()
    service.put("2026-12-12", "WORKDAY", 480, "Рабочая суббота")
    days = service.days("2026-12")
    assert len(days) == 31
    assert days[0].date == date(2026, 12, 1)
    by_date = {d.date: d for d in days}
    assert by_date[date(2026, 12, 12)].source == "OVERRIDE"
    assert by_date[date(2026, 12, 13)].source == "TEMPLATE"
    assert by_date[date(2026, 12, 31)].norm_minutes == 480  # четверг


def test_days_invalid_month_rejected() -> None:
    service, _repo = make_service()
    with pytest.raises(ValidationError):
        service.days("2026-13")
    with pytest.raises(ValidationError):
        service.days("не-месяц")


def test_days_leap_february() -> None:
    service, _repo = make_service()
    assert len(service.days("2028-02")) == 29
    assert len(service.days("2027-02")) == 28


# ------------------------------------------------------------ исключения ---


def test_put_day_off_forces_zero_norm() -> None:
    service, _repo = make_service()
    rule = service.put("2026-12-07", "DAY_OFF", 999, "Выходной")
    assert rule.kind == "DAY_OFF"
    assert rule.norm_minutes == 0
    assert rule.source == "OVERRIDE"
    assert rule.comment == "Выходной"


def test_put_workday_norm_bounds() -> None:
    service, _repo = make_service()
    rule = service.put("2026-12-12", "WORKDAY", 480)
    assert rule.norm_minutes == 480
    with pytest.raises(ValidationError):
        service.put("2026-12-12", "WORKDAY", 0)
    with pytest.raises(ValidationError):
        service.put("2026-12-12", "WORKDAY", 1441)
    with pytest.raises(ValidationError):
        service.put("2026-12-12", "HOLIDAY", 480)


def test_put_replaces_existing_override() -> None:
    service, _repo = make_service()
    service.put("2026-12-07", "DAY_OFF", 0, "первый")
    replaced = service.put("2026-12-07", "WORKDAY", 240, "второй")
    assert replaced.kind == "WORKDAY"
    assert replaced.norm_minutes == 240
    assert replaced.comment == "второй"
    assert service.day("2026-12-07").norm_minutes == 240


def test_invalid_date_rejected() -> None:
    service, _repo = make_service()
    with pytest.raises(ValidationError):
        service.day("2026-12-32")
    with pytest.raises(ValidationError):
        service.put("07.12.2026", "DAY_OFF", 0)


def test_reset_returns_to_template() -> None:
    service, _repo = make_service()
    service.put("2026-12-12", "WORKDAY", 480, "Рабочая суббота")
    service.reset("2026-12-12")
    rule = service.day("2026-12-12")
    assert rule.source == "TEMPLATE"
    assert rule.norm_minutes == 0
    # Повторный сброс идемпотентен.
    service.reset("2026-12-12")


# --------------------------------------------------------------- перенос ---


def test_transfer_workday_to_saturday() -> None:
    service, repo = make_service()
    source_rule, target_rule = service.transfer("2026-12-07", "2026-12-12", "Перенос")
    # Понедельник стал выходным.
    assert source_rule.kind == "DAY_OFF"
    assert source_rule.norm_minutes == 0
    assert source_rule.source == "OVERRIDE"
    assert source_rule.comment == "Перенос"
    # Суббота — рабочий день с исходной нормой 480.
    assert target_rule.kind == "WORKDAY"
    assert target_rule.norm_minutes == 480
    assert target_rule.source == "OVERRIDE"
    # Правила независимы и читаются из репозитория.
    assert repo.get_override(date(2026, 12, 7)).kind == "DAY_OFF"
    assert repo.get_override(date(2026, 12, 12)).norm_minutes == 480


def test_transfer_uses_existing_override_norm_of_source() -> None:
    service, _repo = make_service()
    service.put("2026-12-07", "WORKDAY", 240, "Сокращённый день")
    _source_rule, target_rule = service.transfer("2026-12-07", "2026-12-13")
    assert target_rule.norm_minutes == 240


def test_transfer_same_date_rejected() -> None:
    service, _repo = make_service()
    with pytest.raises(ValidationError) as exc:
        service.transfer("2026-12-07", "2026-12-07")
    assert exc.value.code == "TRANSFER_SAME_DATE"


def test_transfer_zero_norm_source_rejected() -> None:
    service, repo = make_service()
    # Воскресенье по шаблону имеет норму 0 — перенос запрещён.
    with pytest.raises(ValidationError) as exc:
        service.transfer("2026-12-13", "2026-12-14")
    assert exc.value.code == "TRANSFER_SOURCE_NORM_ZERO"
    assert repo.get_override(date(2026, 12, 13)) is None
    assert repo.get_override(date(2026, 12, 14)) is None


def test_transfer_atomic_no_partial_state_on_failure() -> None:
    service, repo = make_service()

    original_put = repo.put_override

    def failing_put(override):
        if override.date == date(2026, 12, 12):
            raise RuntimeError("сбой хранилища на целевой дате")
        return original_put(override)

    repo.put_override = failing_put  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        service.transfer("2026-12-07", "2026-12-12", "Перенос")
    # Ни источник, ни цель не должны остаться в частичном состоянии.
    assert repo.get_override(date(2026, 12, 7)) is None
    assert repo.get_override(date(2026, 12, 12)) is None


def test_transfer_invalid_dates_rejected() -> None:
    service, _repo = make_service()
    with pytest.raises(ValidationError):
        service.transfer("2026-02-30", "2026-12-12")
