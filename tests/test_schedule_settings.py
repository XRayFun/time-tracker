"""Тесты WorkSchedule с профилем норм (provider) и совместимостью по умолчанию."""

from __future__ import annotations

from datetime import date, time

from time_tracker.domain.schedule import WEEKLY_NORM_MINUTES, WorkSchedule
from time_tracker.domain.settings import DefaultSchedule, WeekdayDefault


def profile_with_norms(norms: tuple[int, int, int, int, int, int, int]) -> DefaultSchedule:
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


class TestDefaultWithoutProfile:
    def test_no_args_matches_legacy(self):
        schedule = WorkSchedule()
        assert schedule.rule_for(date(2026, 12, 7)).norm_minutes == 480
        assert schedule.rule_for(date(2026, 12, 11)).norm_minutes == 405
        assert schedule.rule_for(date(2026, 12, 12)).norm_minutes == 0
        assert WEEKLY_NORM_MINUTES == (480, 480, 480, 480, 405, 0, 0)

    def test_none_provider_matches_legacy(self):
        schedule = WorkSchedule(profile_provider=lambda: None)
        assert schedule.rule_for(date(2026, 12, 7)).norm_minutes == 480
        rule = schedule.rule_for(date(2026, 12, 11))
        assert rule.source == "TEMPLATE"
        assert rule.kind == "WORKDAY"


class TestProfileProvider:
    def test_profile_days_used_for_template(self):
        profile = profile_with_norms((600, 600, 600, 600, 240, 0, 0))
        schedule = WorkSchedule(profile_provider=lambda: profile)
        assert schedule.rule_for(date(2026, 12, 7)).norm_minutes == 600
        assert schedule.rule_for(date(2026, 12, 11)).norm_minutes == 240
        assert schedule.rule_for(date(2026, 12, 12)).kind == "DAY_OFF"
        rule = schedule.rule_for(date(2026, 12, 7))
        assert rule.source == "TEMPLATE"

    def test_provider_called_per_request_pickup_without_restart(self):
        state = {"norms": (480, 480, 480, 480, 405, 0, 0)}
        schedule = WorkSchedule(profile_provider=lambda: profile_with_norms(state["norms"]))
        assert schedule.rule_for(date(2026, 12, 7)).norm_minutes == 480
        state["norms"] = (360, 360, 360, 360, 360, 0, 0)
        assert schedule.rule_for(date(2026, 12, 7)).norm_minutes == 360

    def test_month_uses_single_profile_snapshot(self):
        collected = []
        profiles = [profile_with_norms((480, 480, 480, 480, 405, 0, 0))]

        def switching_provider():
            collected.append(1)
            if len(collected) == 1:
                return profiles[0]
            return profile_with_norms((300,) * 7)

        schedule = WorkSchedule(profile_provider=switching_provider)
        rules = schedule.rules_for_month("2026-12")
        assert len(collected) == 1
        legacy = (480, 480, 480, 480, 405, 0, 0)
        assert all(
            rule.norm_minutes == legacy[rule.weekday] or rule.source == "OVERRIDE"
            for rule in rules
        )
        # последующие одиночные запросы уже получают новый профиль
        assert schedule.rule_for(date(2026, 12, 7)).norm_minutes == 300

    def test_override_prioritized_over_profile(self):
        from time_tracker.domain.models import CalendarOverride

        profile = profile_with_norms((600, 600, 600, 600, 240, 0, 0))
        schedule = WorkSchedule(profile_provider=lambda: profile)
        rule = schedule.rule_for(
            date(2026, 12, 7),
            CalendarOverride(date(2026, 12, 7), "DAY_OFF", 0, "праздник"),
        )
        assert rule.source == "OVERRIDE"
        assert rule.norm_minutes == 0
        assert rule.kind == "DAY_OFF"

    def test_month_override_over_profile(self):
        from time_tracker.domain.models import CalendarOverride

        profile = profile_with_norms((600, 600, 600, 600, 240, 0, 0))
        schedule = WorkSchedule(profile_provider=lambda: profile)
        rules = schedule.rules_for_month(
            "2026-12",
            overrides=[CalendarOverride(date(2026, 12, 12), "WORKDAY", 480, None)],
        )
        by_date = {rule.date: rule for rule in rules}
        assert by_date[date(2026, 12, 7)].norm_minutes == 600
        assert by_date[date(2026, 12, 12)].source == "OVERRIDE"
        assert by_date[date(2026, 12, 12)].norm_minutes == 480

    def test_nonstandard_profile_day_kinds(self):
        # ср — выходной, сб — рабочий: нестандартные группы в заголовке/правилах
        norms = (480, 480, 0, 480, 405, 300, 0)
        profile = profile_with_norms(norms)
        schedule = WorkSchedule(profile_provider=lambda: profile)
        assert schedule.rule_for(date(2026, 12, 9)).kind == "DAY_OFF"  # ср
        assert schedule.rule_for(date(2026, 12, 12)).norm_minutes == 300  # сб
