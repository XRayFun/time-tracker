"""Тесты ReportService — единый путь расчёта и отчёта (TZ.md §14, AC-13/14/15)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from time_tracker.application.reporting import ReportService
from time_tracker.domain.errors import ValidationError
from time_tracker.domain.models import CalendarOverride, WorkInterval
from time_tracker.domain.schedule import WEEKLY_NORM_MINUTES, WorkSchedule
from time_tracker.domain.time import MOSCOW_OFFSET, FrozenClock

TZ = timezone(MOSCOW_OFFSET)


def moscow(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


def make_interval(interval_id: int, start: datetime, end: datetime | None) -> WorkInterval:
    moment = start if end is None else end
    return WorkInterval(
        id=interval_id,
        start_at=start,
        end_at=end,
        created_at=start,
        updated_at=moment,
    )


class FakeRepo:
    """Fake хранилища с согласованным контрактом list_for_range(month=...)."""

    def __init__(self, intervals=(), overrides=()):
        self.intervals = list(intervals)
        self.overrides = list(overrides)
        self.mutations = 0
        self.months_requested: list[str] = []

    def list_for_range(self, *, month=None, start=None, end=None):
        self.months_requested.append(month)
        return list(self.intervals)

    def list_overrides(self, *, month=None):
        return list(self.overrides)

    def save_interval(self, interval):
        self.mutations += 1


DECEMBER_CLOCK = FrozenClock(value=moscow(2026, 12, 13, 18, 30))


def make_service(repo, clock=DECEMBER_CLOCK, reports_path=None) -> ReportService:
    return ReportService(
        repo,
        clock,
        calculator=None,
        schedule=WorkSchedule(),
        reports_path=reports_path,
    )


class TestReportGeneration:
    def test_interim_current_month_with_expected_totals(self):
        repo = FakeRepo(
            intervals=(
                make_interval(1, moscow(2026, 12, 1, 9, 0), moscow(2026, 12, 1, 12, 0)),
                make_interval(2, moscow(2026, 12, 1, 13, 0), moscow(2026, 12, 1, 18, 0)),
                make_interval(3, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0)),
                make_interval(4, moscow(2026, 12, 7, 10, 0), moscow(2026, 12, 7, 12, 0)),
                make_interval(5, moscow(2026, 12, 12, 9, 0), moscow(2026, 12, 12, 18, 0)),
            ),
            overrides=(
                CalendarOverride(date(2026, 12, 7), "DAY_OFF", 0, "праздник"),
                CalendarOverride(date(2026, 12, 12), "WORKDAY", 480, None),
            ),
        )
        service = make_service(repo)
        result = service.generate("2026-12")

        assert result.month == "2026-12"
        assert result.generated_at == moscow(2026, 12, 13, 18, 30)
        assert result.interim is True
        assert result.file_path is None
        assert result.calculation.worked_seconds == 28 * 3600
        assert result.calculation.norm_seconds == 69 * 3600 + 30 * 60
        assert result.calculation.overtime_seconds == 4 * 3600
        assert result.calculation.shortfall_seconds == 45 * 3600 + 30 * 60
        assert result.calculation.balance_seconds == -(41 * 3600 + 30 * 60)
        assert result.calculation.days_with_records == 4
        assert result.calculation.interval_count == 5
        assert "Статус: промежуточный отчёт за текущий месяц" in result.markdown

    def test_current_month_norm_only_through_today(self):
        repo = FakeRepo()
        result = make_service(repo).generate("2026-12")
        expected_norm = sum(
            WEEKLY_NORM_MINUTES[(date(2026, 12, 1) + timedelta(days=i)).weekday()]
            for i in range(13)
        ) * 60
        assert result.calculation.norm_seconds == expected_norm
        assert result.calculation.days[-1].date == date(2026, 12, 13)
        # Будущие даты не увеличивают недоработку: shortfall только по прошедшим дням
        assert result.calculation.shortfall_seconds > 0

    def test_past_month_is_final_with_full_norm(self):
        clock = FrozenClock(value=moscow(2027, 1, 5, 12, 0))
        repo = FakeRepo()
        result = make_service(repo, clock=clock).generate("2026-11")
        assert result.interim is False
        assert "Статус: итоговый отчёт за прошедший месяц" in result.markdown
        rules = WorkSchedule().rules_for_month("2026-11")
        assert result.calculation.norm_seconds == sum(r.norm_minutes for r in rules) * 60
        assert result.calculation.days[-1].date == date(2026, 11, 30)

    def test_future_month_rejected_with_kernel_error(self):
        repo = FakeRepo()
        service = make_service(repo)
        with pytest.raises(ValidationError) as exc:
            service.generate("2027-01")
        assert exc.value.code == "REPORT_PERIOD_IN_FUTURE"
        assert repo.months_requested == []

    def test_invalid_month_rejected(self):
        with pytest.raises(ValidationError) as exc:
            make_service(FakeRepo()).generate("2026-13")
        assert exc.value.code == "INVALID_MONTH"

    def test_repo_with_date_range_signature_is_supported(self):
        class DateRangeRepo:
            def __init__(self):
                self.bounds = None

            def list_for_range(self, *, date_from=None, date_to=None):
                self.bounds = (date_from, date_to)
                return [make_interval(1, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0))]

        repo = DateRangeRepo()
        result = make_service(repo).generate("2026-12")
        assert repo.bounds == (moscow(2026, 12, 1, 0), moscow(2027, 1, 1, 0))
        assert result.calculation.worked_seconds == 9 * 3600

    def test_repo_with_list_intervals_signature_is_supported(self):
        class ListIntervalsRepo:
            def list_intervals(self, *, month=None, include_deleted=False, limit=None):
                return [make_interval(1, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0))]

        result = make_service(ListIntervalsRepo()).generate("2026-12")
        assert result.calculation.worked_seconds == 9 * 3600


class TestActiveInterval:
    def test_include_active_counts_to_cutoff_without_db_changes(self):
        active = make_interval(1, moscow(2026, 12, 13, 9, 0), None)
        repo = FakeRepo(intervals=(active,))
        result = make_service(repo).generate("2026-12", include_active=True)

        assert result.calculation.worked_seconds == 34200
        assert repo.mutations == 0
        assert repo.intervals[0].end_at is None
        assert "незавершён" in result.markdown

    def test_exclude_active_leaves_it_out_and_reports_condition(self):
        active = make_interval(1, moscow(2026, 12, 13, 9, 0), None)
        closed = make_interval(2, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0))
        repo = FakeRepo(intervals=(active, closed))
        result = make_service(repo).generate("2026-12", include_active=False)

        assert result.calculation.worked_seconds == 9 * 3600
        assert result.calculation.excluded_active_interval_ids == [1]
        assert repo.mutations == 0
        assert (
            "- Активные интервалы, не учтённые в расчёте: #1." in result.markdown
        )


class TestDeterminismAndSaving:
    def test_same_state_produces_identical_model_and_markdown(self):
        intervals = (
            make_interval(1, moscow(2026, 12, 1, 9, 0), moscow(2026, 12, 1, 12, 0)),
            make_interval(2, moscow(2026, 12, 13, 9, 0), None),
        )
        repo = FakeRepo(
            intervals=intervals,
            overrides=(CalendarOverride(date(2026, 12, 7), "DAY_OFF", 0, None),),
        )
        service = make_service(repo)
        first = service.generate("2026-12")
        second = service.generate("2026-12")
        assert first.markdown == second.markdown
        assert first.generated_at == second.generated_at
        assert first.calculation == second.calculation

    def test_save_to_file_writes_utf8_and_returns_path(self, tmp_path):
        reports_path = tmp_path / "reports"
        repo = FakeRepo(
            intervals=(
                make_interval(1, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0)),
            )
        )
        service = make_service(repo, reports_path=reports_path)
        result = service.generate("2026-12", save_to_file=True)
        assert result.file_path == reports_path / "work-time-2026-12.md"
        assert result.file_path.read_text(encoding="utf-8") == result.markdown

    def test_save_false_creates_no_file(self, tmp_path):
        repo = FakeRepo()
        service = make_service(repo, reports_path=tmp_path)
        result = service.generate("2026-12", save_to_file=False)
        assert result.file_path is None
        assert list(tmp_path.iterdir()) == []

    def test_repeated_save_never_overwrites(self, tmp_path):
        repo = FakeRepo()
        service = make_service(repo, reports_path=tmp_path)
        first = service.generate("2026-12", save_to_file=True)
        second = service.generate("2026-12", save_to_file=True)
        third = service.generate("2026-12", save_to_file=True)
        assert first.file_path.name == "work-time-2026-12.md"
        assert second.file_path.name == "work-time-2026-12_183000.md"
        assert third.file_path.name == "work-time-2026-12_183000_01.md"
        assert len(list(tmp_path.iterdir())) == 3

    def test_save_without_reports_path_is_error(self):
        service = make_service(FakeRepo())
        with pytest.raises(ValidationError) as exc:
            service.generate("2026-12", save_to_file=True)
        assert exc.value.code == "REPORTS_PATH_REQUIRED"
