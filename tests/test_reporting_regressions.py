from __future__ import annotations

from datetime import date

from time_tracker.domain.calculator import TimeCalculator
from time_tracker.domain.models import CalendarOverride, WorkInterval
from time_tracker.domain.schedule import WorkSchedule
from time_tracker.domain.time import parse_moscow_datetime
from time_tracker.reporting.markdown import render_month_report


def test_workday_override_without_records_is_listed_as_missing_work() -> None:
    now = parse_moscow_datetime("2026-12-31T18:00:00+03:00")
    rules = WorkSchedule().rules_for_month(
        "2026-12",
        [CalendarOverride(date=date(2026, 12, 12), kind="WORKDAY", norm_minutes=480)],
    )
    calculation = TimeCalculator().calculate_month("2026-12", [], rules, now)
    markdown = render_month_report(calculation)
    missing = next(line for line in markdown.splitlines() if line.startswith("- Рабочие дни без записей:"))
    assert "12.12" in missing


def test_excluded_active_interval_does_not_claim_no_active_intervals() -> None:
    now = parse_moscow_datetime("2026-12-03T12:00:00+03:00")
    active = WorkInterval(
        id=1,
        start_at=parse_moscow_datetime("2026-12-03T09:00:00+03:00"),
        end_at=None,
        created_at=now,
        updated_at=now,
    )
    rules = WorkSchedule().rules_for_month("2026-12")
    calculation = TimeCalculator().calculate_month(
        "2026-12", [active], rules, now, include_active=False
    )
    markdown = render_month_report(calculation)
    assert "Активные интервалы, не учтённые в расчёте: #1" in markdown
    assert "Незавершённых интервалов на момент формирования нет" not in markdown
