"""Тесты отчёта с профилем норм: заголовок из DayRule и смена профиля."""

from __future__ import annotations

from datetime import date, datetime, time, timezone

from time_tracker.domain.calculator import TimeCalculator
from time_tracker.domain.models import WorkInterval
from time_tracker.domain.schedule import WorkSchedule
from time_tracker.domain.settings import DefaultSchedule, WeekdayDefault
from time_tracker.domain.time import MOSCOW_OFFSET, FrozenClock
from time_tracker.reporting.markdown import (
    format_schedule_line,
    render_month_report,
    weekly_norms_from_days,
)

TZ = timezone(MOSCOW_OFFSET)


def profile_with_norms(norms: tuple[int, ...]) -> DefaultSchedule:
    return DefaultSchedule(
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


def moscow(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


def make_interval(interval_id, start, end):
    return WorkInterval(
        id=interval_id, start_at=start, end_at=end, created_at=start, updated_at=end
    )


def calculate_month(norms, intervals, clock_value):
    schedule = WorkSchedule(profile_provider=lambda: profile_with_norms(norms))
    rules = schedule.rules_for_month(clock_value.strftime("%Y-%m"))
    clock = FrozenClock(value=clock_value)
    return TimeCalculator().calculate_month(
        clock_value.strftime("%Y-%m"), list(intervals), rules, clock.now(), True
    )


LEGACY = (480, 480, 480, 480, 405, 0, 0)
CUSTOM = (360, 360, 360, 360, 360, 0, 0)

INTERVALS = (
    make_interval(1, moscow(2026, 12, 1, 9, 0), moscow(2026, 12, 1, 18, 0)),
    make_interval(2, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0)),
)
CLOCK = moscow(2026, 12, 13, 18, 30)


class TestProfileChangeAffectsCalculation:
    def test_norm_shortfall_overtime_change_worked_not(self):
        legacy = calculate_month(LEGACY, INTERVALS, CLOCK)
        custom = calculate_month(CUSTOM, INTERVALS, CLOCK)
        assert legacy.worked_seconds == custom.worked_seconds == 18 * 3600
        assert legacy.norm_seconds != custom.norm_seconds
        # норма меньше → недоработка меньше, переработки больше
        assert custom.shortfall_seconds < legacy.shortfall_seconds
        assert custom.overtime_seconds >= legacy.overtime_seconds
        assert legacy.balance_seconds != custom.balance_seconds
        # фактические секунды по дням не изменились
        for legacy_day, custom_day in zip(legacy.days, custom.days):
            assert legacy_day.worked_seconds == custom_day.worked_seconds


class TestHeaderFromRules:
    def test_weekly_norms_from_days_legacy_header_identical_to_tz(self):
        calculation = calculate_month(LEGACY, INTERVALS, CLOCK)
        norms = weekly_norms_from_days(calculation.days)
        assert norms == LEGACY
        assert format_schedule_line(norms) == (
            "пн–чт 8 ч 00 мин, пт 6 ч 45 мин, сб–вс выходные"
        )

    def test_report_header_reflects_custom_profile(self):
        calculation = calculate_month(CUSTOM, INTERVALS, CLOCK)
        report = render_month_report(calculation)
        assert "График: пн–пт 6 ч 00 мин, сб–вс выходные" in report

    def test_report_header_skips_override_rules(self):
        from time_tracker.domain.models import CalendarOverride

        schedule = WorkSchedule(profile_provider=lambda: profile_with_norms(CUSTOM))
        rules = schedule.rules_for_month(
            "2026-12",
            overrides=[CalendarOverride(date(2026, 12, 1), "DAY_OFF", 0, "праздник")],
        )
        clock = FrozenClock(value=CLOCK)
        calculation = TimeCalculator().calculate_month(
            "2026-12", list(INTERVALS), rules, clock.now(), True
        )
        report = render_month_report(calculation)
        assert "График: пн–пт 6 ч 00 мин, сб–вс выходные" in report

    def test_nonstandard_profile_groups(self):
        norms = (480, 480, 0, 480, 405, 300, 0)
        calculation = calculate_month(norms, INTERVALS, CLOCK)
        report = render_month_report(calculation)
        assert "График: пн–вт 8 ч 00 мин, ср выходные, чт 8 ч 00 мин, пт 6 ч 45 мин, сб 5 ч 00 мин, вс выходные" in report


class TestInterim:
    def test_current_month_stays_interim(self):
        calculation = calculate_month(CUSTOM, INTERVALS, CLOCK)
        assert calculation.interim is True
        report = render_month_report(calculation)
        assert "Статус: промежуточный отчёт за текущий месяц" in report
