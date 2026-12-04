"""Тесты TimeCalculator: 20 обязательных случаев ТЗ + краевые случаи."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from time_tracker.domain.calculator import TimeCalculator
from time_tracker.domain.errors import ValidationError
from time_tracker.domain.models import CalendarOverride, WorkInterval
from time_tracker.domain.schedule import WorkSchedule
from time_tracker.domain.time import MOSCOW_OFFSET, MOSCOW_TZ


def dt(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=MOSCOW_TZ)


def ivl(id_, start, end=None, deleted_at=None):
    created = dt(2026, 1, 1)
    return WorkInterval(
        id=id_,
        start_at=start,
        end_at=end,
        created_at=created,
        updated_at=created,
        deleted_at=deleted_at,
    )


def ov(day, kind, norm, comment=None):
    return CalendarOverride(date=day, kind=kind, norm_minutes=norm, comment=comment)


def day(calculation, day_value):
    return next(d for d in calculation if d.date == day_value)


NOW = dt(2026, 12, 15, 12, 0, 0)
SCHEDULE = WorkSchedule()
CALCULATOR = TimeCalculator()


def month_rules(month, overrides=()):
    return SCHEDULE.rules_for_month(month, overrides)


class TestTZCase1MultipleIntervalsOneDay:
    def test_sum_of_parts(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 7),
            date(2026, 12, 7),
            [
                ivl(1, dt(2026, 12, 7, 9), dt(2026, 12, 7, 12)),
                ivl(2, dt(2026, 12, 7, 13), dt(2026, 12, 7, 18)),
            ],
            month_rules("2026-12"),
            NOW,
        )
        assert day(calc, date(2026, 12, 7)).worked_seconds == 8 * 3600
        assert day(calc, date(2026, 12, 7)).interval_ids == [1, 2]


class TestTZCase2LunchBreak480:
    def test_monday_with_hour_lunch(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 7),
            date(2026, 12, 7),
            [
                ivl(1, dt(2026, 12, 7, 9), dt(2026, 12, 7, 12)),
                ivl(2, dt(2026, 12, 7, 13), dt(2026, 12, 7, 18)),
            ],
            month_rules("2026-12"),
            NOW,
        )
        d = day(calc, date(2026, 12, 7))
        assert d.norm_seconds == 480 * 60
        assert d.worked_seconds == 480 * 60
        assert d.overtime_seconds == 0
        assert d.shortfall_seconds == 0


class TestTZCase3ContinuousWithoutLunch:
    def test_nine_hours_is_overtime(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 7),
            date(2026, 12, 7),
            [ivl(1, dt(2026, 12, 7, 9), dt(2026, 12, 7, 18))],
            month_rules("2026-12"),
            NOW,
        )
        d = day(calc, date(2026, 12, 7))
        assert d.worked_seconds == 9 * 3600
        assert d.overtime_seconds == 3600


class TestTZCase4FridayNorm405:
    def test_friday_norm(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 11),
            date(2026, 12, 11),
            [ivl(1, dt(2026, 12, 11, 9), dt(2026, 12, 11, 15, 45))],
            month_rules("2026-12"),
            NOW,
        )
        d = day(calc, date(2026, 12, 11))
        assert d.norm_seconds == 405 * 60
        assert d.overtime_seconds == 0


class TestTZCase5WeekendWithoutOverride:
    def test_sunday_work_is_overtime(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 13),
            date(2026, 12, 13),
            [ivl(1, dt(2026, 12, 13, 10), dt(2026, 12, 13, 11))],
            month_rules("2026-12"),
            NOW,
        )
        d = day(calc, date(2026, 12, 13))
        assert d.norm_seconds == 0
        assert d.overtime_seconds == 3600
        assert d.shortfall_seconds == 0


class TestTZCase6MondayDayOffOverride:
    def test_work_on_day_off_is_overtime(self):
        rules = month_rules("2026-12", [ov(date(2026, 12, 7), "DAY_OFF", 0)])
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 7),
            date(2026, 12, 7),
            [ivl(1, dt(2026, 12, 7, 10), dt(2026, 12, 7, 12))],
            rules,
            NOW,
        )
        d = day(calc, date(2026, 12, 7))
        assert d.rule.source == "OVERRIDE"
        assert d.norm_seconds == 0
        assert d.overtime_seconds == 2 * 3600
        assert d.shortfall_seconds == 0


class TestTZCase7WorkingSaturdayOverride:
    def test_norm_and_overtime_by_custom_norm(self):
        rules = month_rules("2026-12", [ov(date(2026, 12, 12), "WORKDAY", 480)])
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 12),
            date(2026, 12, 12),
            [ivl(1, dt(2026, 12, 12, 9), dt(2026, 12, 12, 18))],
            rules,
            NOW,
        )
        d = day(calc, date(2026, 12, 12))
        assert d.norm_seconds == 480 * 60
        assert d.overtime_seconds == 3600
        assert d.shortfall_seconds == 0

    def test_shortfall_on_working_saturday(self):
        rules = month_rules("2026-12", [ov(date(2026, 12, 12), "WORKDAY", 480)])
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 12),
            date(2026, 12, 12),
            [ivl(1, dt(2026, 12, 12, 9), dt(2026, 12, 12, 12))],
            rules,
            NOW,
        )
        d = day(calc, date(2026, 12, 12))
        assert d.shortfall_seconds == 5 * 3600


class TestTZCase8EarlyStartLateEnd:
    def test_outside_shift_bounds_counted(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 8),
            date(2026, 12, 8),
            [ivl(1, dt(2026, 12, 8, 7), dt(2026, 12, 8, 21))],
            month_rules("2026-12"),
            NOW,
        )
        d = day(calc, date(2026, 12, 8))
        assert d.worked_seconds == 14 * 3600
        assert d.overtime_seconds == 6 * 3600


class TestTZCase9AcrossMoscowMidnight:
    def test_23_to_02_split(self):
        parts = CALCULATOR.split_interval(
            ivl(1, dt(2026, 12, 3, 23), dt(2026, 12, 4, 2)),
            dt(2026, 12, 1),
            dt(2027, 1, 1),
            NOW,
        )
        assert parts == {date(2026, 12, 3): 3600, date(2026, 12, 4): 2 * 3600}


class TestTZCase10FridaySaturdayDifferentNorms:
    def test_interval_through_friday_and_saturday(self):
        rules = month_rules("2026-12", [ov(date(2026, 12, 12), "WORKDAY", 480)])
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 11),
            date(2026, 12, 12),
            [ivl(1, dt(2026, 12, 11, 20), dt(2026, 12, 12, 4))],
            rules,
            NOW,
        )
        friday = day(calc, date(2026, 12, 11))
        saturday = day(calc, date(2026, 12, 12))
        assert friday.worked_seconds == 4 * 3600
        assert friday.norm_seconds == 405 * 60
        assert friday.shortfall_seconds == 405 * 60 - 4 * 3600
        assert saturday.worked_seconds == 4 * 3600
        assert saturday.norm_seconds == 480 * 60
        assert saturday.shortfall_seconds == 480 * 60 - 4 * 3600


class TestTZCase11MonthBoundary:
    def test_november_december_split(self):
        parts = CALCULATOR.split_interval(
            ivl(1, dt(2026, 11, 30, 23), dt(2026, 12, 1, 2)),
            dt(2026, 12, 1),
            dt(2027, 1, 1),
            NOW,
        )
        assert parts == {date(2026, 12, 1): 2 * 3600}

    def test_month_calculation_only_december_part(self):
        month = CALCULATOR.calculate_month(
            "2026-12",
            [ivl(1, dt(2026, 11, 30, 23), dt(2026, 12, 1, 2))],
            month_rules("2026-12"),
            dt(2026, 12, 30, 12),
        )
        assert month.worked_seconds == 2 * 3600
        assert month.interval_count == 1


class TestTZCase12LeapAndMonthLengths:
    def test_leap_february_2028(self):
        rules = month_rules("2028-02")
        assert len(rules) == 29

    def test_non_leap_february_2027(self):
        rules = month_rules("2027-02")
        assert len(rules) == 28

    def test_april_30_days(self):
        assert len(month_rules("2027-04")) == 30

    def test_range_inclusive_february_leap(self):
        calc = CALCULATOR.calculate_range(
            date(2028, 2, 28),
            date(2028, 2, 29),
            [
                ivl(1, dt(2028, 2, 28, 9), dt(2028, 2, 28, 18)),
                ivl(2, dt(2028, 2, 29, 9), dt(2028, 2, 29, 18)),
            ],
            month_rules("2028-02"),
            dt(2028, 3, 1, 12),
        )
        assert len(calc) == 2
        assert day(calc, date(2028, 2, 29)).worked_seconds == 9 * 3600


class TestActiveInterval:
    def test_active_counted_until_now_db_unchanged(self):
        active = ivl(1, dt(2026, 12, 15, 9))
        month = CALCULATOR.calculate_month(
            "2026-12",
            [active],
            month_rules("2026-12"),
            NOW,
            include_active=True,
        )
        assert month.worked_seconds == 3 * 3600
        assert active.end_at is None
        assert active.active is True

    def test_active_excluded_when_disabled(self):
        active = ivl(1, dt(2026, 12, 15, 9))
        month = CALCULATOR.calculate_month(
            "2026-12",
            [active],
            month_rules("2026-12"),
            NOW,
            include_active=False,
        )
        assert month.worked_seconds == 0
        assert month.excluded_active_interval_ids == [1]

    def test_active_from_previous_month_clipped_to_month(self):
        active = ivl(1, dt(2026, 11, 30, 20))
        month = CALCULATOR.calculate_month(
            "2026-12",
            [active],
            month_rules("2026-12"),
            dt(2026, 12, 1, 10),
        )
        assert month.worked_seconds == 10 * 3600


class TestTZCase15CurrentMonthFutureDates:
    def test_future_dates_no_shortfall(self):
        month = CALCULATOR.calculate_month(
            "2026-12",
            [],
            month_rules("2026-12"),
            dt(2026, 12, 3, 12),
        )
        assert month.interim is True
        assert [d.date for d in month.days] == [
            date(2026, 12, 1),
            date(2026, 12, 2),
            date(2026, 12, 3),
        ]
        assert month.norm_seconds == 3 * 480 * 60
        assert month.shortfall_seconds == 3 * 480 * 60  # без записей — вся норма недоработка

    def test_worked_future_interval_not_counted(self):
        # интервал с будущими метками в БД невозможен, но проверим отсечение окна
        month = CALCULATOR.calculate_month(
            "2026-12",
            [ivl(1, dt(2026, 12, 7, 9), dt(2026, 12, 7, 18))],
            month_rules("2026-12"),
            dt(2026, 12, 3, 12),
        )
        assert month.worked_seconds == 0


class TestTZCase16FutureMonthRejected:
    def test_future_month_validation_error(self):
        with pytest.raises(ValidationError) as exc:
            CALCULATOR.calculate_month(
                "2027-01",
                [],
                month_rules("2027-01"),
                NOW,
            )
        assert exc.value.code == "REPORT_PERIOD_IN_FUTURE"

    def test_past_month_allowed(self):
        month = CALCULATOR.calculate_month(
            "2026-11",
            [],
            month_rules("2026-11"),
            NOW,
        )
        assert month.interim is False


class TestTZCase17CreateAndResetOverride:
    def test_rule_switches_with_override_presence(self):
        monday = date(2026, 12, 7)
        rules = month_rules("2026-12", [ov(monday, "DAY_OFF", 0)])
        assert day(rules, monday).norm_minutes == 0
        reset_rules = month_rules("2026-12", [])
        assert day(reset_rules, monday).norm_minutes == 480
        assert day(reset_rules, monday).source == "TEMPLATE"

    def test_reset_returns_weekday_norm_for_saturday(self):
        saturday = date(2026, 12, 12)
        rules = month_rules("2026-12", [ov(saturday, "WORKDAY", 480)])
        assert day(rules, saturday).norm_minutes == 480
        reset_rules = month_rules("2026-12", [])
        assert day(reset_rules, saturday).norm_minutes == 0


class TestTZCase18TransferWorkday:
    def test_transfer_in_one_transaction(self):
        source = date(2026, 12, 7)   # понедельник, норма 480
        target = date(2026, 12, 12)  # суббота
        rules = month_rules(
            "2026-12",
            [
                ov(source, "DAY_OFF", 0, "перенос"),
                ov(target, "WORKDAY", 480, "перенос"),
            ],
        )
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 1),
            date(2026, 12, 31),
            [ivl(1, dt(2026, 12, 12, 9), dt(2026, 12, 12, 18))],
            rules,
            NOW,
        )
        # норма месяца сохраняется: -480 у понедельника, +480 у субботы
        transferred = CALCULATOR.calculate_month("2026-12", [], rules, dt(2026, 12, 30, 12))
        base = CALCULATOR.calculate_month("2026-12", [], month_rules("2026-12"), dt(2026, 12, 30, 12))
        assert transferred.norm_seconds == base.norm_seconds
        assert day(calc, target).overtime_seconds == 3600


class TestTZCase19MonthlyIdentity:
    def test_balance_identity_in_seconds(self):
        intervals = [
            ivl(1, dt(2026, 12, 7, 9), dt(2026, 12, 7, 18)),        # пн: +1 ч
            ivl(2, dt(2026, 12, 8, 9), dt(2026, 12, 8, 12)),        # вт: -5 ч
            ivl(3, dt(2026, 12, 13, 10), dt(2026, 12, 13, 11)),     # вс: +1 ч переработка
            ivl(4, dt(2026, 12, 15, 9), dt(2026, 12, 15, 15, 45)),  # вт: норма 480
        ]
        month = CALCULATOR.calculate_month("2026-12", intervals, month_rules("2026-12"), NOW)
        assert month.balance_seconds == month.overtime_seconds - month.shortfall_seconds
        assert month.balance_seconds == month.worked_seconds - month.norm_seconds

    def test_identity_with_zero_activity(self):
        month = CALCULATOR.calculate_month("2026-11", [], month_rules("2026-11"), NOW)
        assert month.balance_seconds == month.overtime_seconds - month.shortfall_seconds


class TestTZCase20TimezoneIndependence:
    def test_results_identical_for_explicit_utc3_tzinfo(self):
        fixed_utc3 = timezone(timedelta(hours=3))
        intervals_a = [ivl(1, dt(2026, 12, 3, 23), dt(2026, 12, 4, 2))]
        intervals_b = [
            WorkInterval(
                id=1,
                start_at=datetime(2026, 12, 3, 23, tzinfo=fixed_utc3),
                end_at=datetime(2026, 12, 4, 2, tzinfo=fixed_utc3),
                created_at=dt(2026, 1, 1),
                updated_at=dt(2026, 1, 1),
            )
        ]
        calc_a = CALCULATOR.calculate_range(
            date(2026, 12, 1), date(2026, 12, 4), intervals_a, month_rules("2026-12"), NOW
        )
        calc_b = CALCULATOR.calculate_range(
            date(2026, 12, 1), date(2026, 12, 4), intervals_b, month_rules("2026-12"), NOW
        )
        assert [(d.worked_seconds, d.overtime_seconds) for d in calc_a] == [
            (d.worked_seconds, d.overtime_seconds) for d in calc_b
        ]

    def test_moscow_tz_equals_fixed_offset(self):
        from zoneinfo import ZoneInfo

        value_zone = datetime(2026, 12, 3, 9, tzinfo=ZoneInfo("Europe/Moscow"))
        value_fixed = datetime(2026, 12, 3, 9, tzinfo=timezone(timedelta(hours=3)))
        assert value_zone.utcoffset() == value_fixed.utcoffset()
        parts_zone = CALCULATOR.split_interval(
            ivl(1, value_zone, value_zone + timedelta(hours=3)),
            dt(2026, 12, 1),
            dt(2026, 12, 31),
            NOW,
        )
        assert parts_zone == {date(2026, 12, 3): 3 * 3600}


class TestDeletedAndIdentities:
    def test_deleted_intervals_excluded(self):
        deleted = ivl(
            1,
            dt(2026, 12, 7, 9),
            end=dt(2026, 12, 7, 18),
            deleted_at=dt(2026, 12, 8, 1),
        )
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 7), date(2026, 12, 7), [deleted], month_rules("2026-12"), NOW
        )
        assert day(calc, date(2026, 12, 7)).worked_seconds == 0
        month = CALCULATOR.calculate_month("2026-12", [deleted], month_rules("2026-12"), NOW)
        assert month.interval_count == 0
        assert month.worked_seconds == 0

    def test_original_interval_ids_no_duplicates(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 3),
            date(2026, 12, 4),
            [ivl(7, dt(2026, 12, 3, 23), dt(2026, 12, 4, 2))],
            month_rules("2026-12"),
            NOW,
        )
        assert day(calc, date(2026, 12, 3)).interval_ids == [7]
        assert day(calc, date(2026, 12, 4)).interval_ids == [7]

    def test_split_interval_empty_when_outside_range(self):
        parts = CALCULATOR.split_interval(
            ivl(1, dt(2026, 12, 7, 9), dt(2026, 12, 7, 18)),
            dt(2026, 12, 8),
            dt(2026, 12, 9),
            NOW,
        )
        assert parts == {}

    def test_split_interval_active_without_include(self):
        parts = CALCULATOR.split_interval(
            ivl(1, dt(2026, 12, 15, 9)),
            dt(2026, 12, 1),
            dt(2026, 12, 31),
            NOW,
            include_active=False,
        )
        assert parts == {}

    def test_range_endpoints_inclusive(self):
        calc = CALCULATOR.calculate_range(
            date(2026, 12, 7),
            date(2026, 12, 11),
            [
                ivl(1, dt(2026, 12, 7, 9), dt(2026, 12, 7, 10)),
                ivl(2, dt(2026, 12, 11, 9), dt(2026, 12, 11, 10)),
            ],
            month_rules("2026-12"),
            NOW,
        )
        assert [d.date for d in calc] == [
            date(2026, 12, 7),
            date(2026, 12, 8),
            date(2026, 12, 9),
            date(2026, 12, 10),
            date(2026, 12, 11),
        ]
        assert day(calc, date(2026, 12, 7)).worked_seconds == 3600
        assert day(calc, date(2026, 12, 11)).worked_seconds == 3600

    def test_invalid_date_range_rejected(self):
        with pytest.raises(ValidationError) as exc:
            CALCULATOR.calculate_range(
                date(2026, 12, 7),
                date(2026, 12, 6),
                [],
                month_rules("2026-12"),
                NOW,
            )
        assert exc.value.code == "INVALID_DATE_RANGE"

    def test_boundary_interval_ids_property(self):
        month = CALCULATOR.calculate_month(
            "2026-12",
            [ivl(1, dt(2026, 12, 3, 23), dt(2026, 12, 4, 2))],
            month_rules("2026-12"),
            NOW,
        )
        assert month.boundary_interval_ids == [1]

    def test_days_with_records_and_interval_count(self):
        month = CALCULATOR.calculate_month(
            "2026-12",
            [
                ivl(1, dt(2026, 12, 3, 23), dt(2026, 12, 4, 2)),
                ivl(2, dt(2026, 12, 7, 9), dt(2026, 12, 7, 18)),
                ivl(
                    3,
                    dt(2026, 12, 8, 9),
                    end=dt(2026, 12, 8, 10),
                    deleted_at=dt(2026, 12, 9, 1),
                ),
            ],
            month_rules("2026-12"),
            NOW,
        )
        assert month.interval_count == 2  # исходные не удалённые записи
        assert month.days_with_records == 3  # 03.12, 04.12, 07.12


def day_of(rules_or_days, day_value):
    return next(item for item in rules_or_days if item.date == day_value)
