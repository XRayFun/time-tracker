"""Тесты WorkSchedule: недельный шаблон и календарные исключения."""

from __future__ import annotations

from datetime import date

import pytest

from time_tracker.domain.errors import ValidationError
from time_tracker.domain.models import CalendarOverride
from time_tracker.domain.schedule import WEEKLY_NORM_MINUTES, WorkSchedule


@pytest.fixture()
def schedule():
    return WorkSchedule()


def override(year, month, day, kind, norm, comment=None):
    return CalendarOverride(date=date(year, month, day), kind=kind, norm_minutes=norm, comment=comment)


class TestWeeklyTemplate:
    def test_monday_thursday_norm_480(self, schedule):
        for day, weekday in [(7, 0), (8, 1), (9, 2), (10, 3)]:
            rule = schedule.rule_for(date(2026, 12, day))
            assert rule.norm_minutes == 480
            assert rule.weekday == weekday
            assert rule.kind == "WORKDAY"
            assert rule.source == "TEMPLATE"

    def test_friday_norm_405(self, schedule):
        rule = schedule.rule_for(date(2026, 12, 11))  # пятница
        assert rule.norm_minutes == 405

    def test_weekend_norm_0(self, schedule):
        saturday = schedule.rule_for(date(2026, 12, 12))
        sunday = schedule.rule_for(date(2026, 12, 13))
        assert saturday.norm_minutes == 0
        assert sunday.norm_minutes == 0
        assert saturday.kind == "DAY_OFF"
        assert sunday.kind == "DAY_OFF"

    def test_standard_week_sum(self, schedule):
        days = [date(2026, 12, 7 + i) for i in range(7)]  # пн..вс
        total = sum(schedule.rule_for(day).norm_minutes for day in days)
        assert total == 2325

    def test_template_table_matches_constant(self, schedule):
        assert WEEKLY_NORM_MINUTES == (480, 480, 480, 480, 405, 0, 0)


class TestOverrides:
    def test_weekday_day_off(self, schedule):
        rule = schedule.rule_for(date(2026, 12, 7), override(2026, 12, 7, "DAY_OFF", 0, "перенос"))
        assert rule.norm_minutes == 0
        assert rule.kind == "DAY_OFF"
        assert rule.source == "OVERRIDE"
        assert rule.comment == "перенос"

    def test_working_saturday(self, schedule):
        rule = schedule.rule_for(date(2026, 12, 12), override(2026, 12, 12, "WORKDAY", 480))
        assert rule.norm_minutes == 480
        assert rule.kind == "WORKDAY"
        assert rule.source == "OVERRIDE"

    def test_custom_norm_any_date(self, schedule):
        rule = schedule.rule_for(date(2026, 12, 9), override(2026, 12, 9, "WORKDAY", 240))
        assert rule.norm_minutes == 240

    def test_day_off_with_nonzero_norm_rejected(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rule_for(date(2026, 12, 7), override(2026, 12, 7, "DAY_OFF", 480))
        assert exc.value.code == "INVALID_OVERRIDE_NORM"

    def test_workday_zero_norm_rejected(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rule_for(date(2026, 12, 7), override(2026, 12, 7, "WORKDAY", 0))
        assert exc.value.code == "INVALID_OVERRIDE_NORM"

    def test_workday_above_1440_rejected(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rule_for(date(2026, 12, 7), override(2026, 12, 7, "WORKDAY", 1441))
        assert exc.value.code == "INVALID_OVERRIDE_NORM"

    def test_wrong_kind_rejected(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rule_for(date(2026, 12, 7), override(2026, 12, 7, "HOLIDAY", 0))
        assert exc.value.code == "INVALID_OVERRIDE_KIND"

    def test_override_for_other_date_rejected(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rule_for(date(2026, 12, 8), override(2026, 12, 7, "DAY_OFF", 0))
        assert exc.value.code == "OVERRIDE_DATE_MISMATCH"

    def test_duplicate_override_in_month_rejected(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rules_for_month(
                "2026-12",
                overrides=[
                    override(2026, 12, 7, "DAY_OFF", 0),
                    override(2026, 12, 7, "WORKDAY", 480),
                ],
            )
        assert exc.value.code == "OVERRIDE_DUPLICATE"


class TestRulesForMonth:
    def test_december_has_31_days(self, schedule):
        rules = schedule.rules_for_month("2026-12")
        assert len(rules) == 31
        assert rules[0].date == date(2026, 12, 1)
        assert rules[-1].date == date(2026, 12, 31)

    def test_norm_month_december_2026(self, schedule):
        rules = schedule.rules_for_month("2026-12")
        total = sum(rule.norm_minutes for rule in rules)
        # 1.12.2026 — вторник: 19 пн–чт по 480 + 4 пятницы по 405.
        assert total == 19 * 480 + 4 * 405
        assert total == 10740

    def test_applies_overrides(self, schedule):
        rules = schedule.rules_for_month(
            "2026-12",
            overrides=[
                override(2026, 12, 7, "DAY_OFF", 0),
                override(2026, 12, 12, "WORKDAY", 480),
            ],
        )
        by_date = {rule.date: rule for rule in rules}
        assert by_date[date(2026, 12, 7)].kind == "DAY_OFF"
        assert by_date[date(2026, 12, 12)].norm_minutes == 480
        assert by_date[date(2026, 12, 8)].source == "TEMPLATE"

    def test_invalid_month_format(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rules_for_month("2026/12")
        assert exc.value.code == "INVALID_MONTH"

    def test_invalid_month_number(self, schedule):
        with pytest.raises(ValidationError) as exc:
            schedule.rules_for_month("2026-13")
        assert exc.value.code == "INVALID_MONTH"
