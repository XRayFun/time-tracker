"""Тесты Markdown-рендера отчёта (TZ.md §14.4, AC-07)."""

from __future__ import annotations

from datetime import date, datetime, timezone

from time_tracker.domain.calculator import TimeCalculator
from time_tracker.domain.models import CalendarOverride, WorkInterval
from time_tracker.domain.schedule import WorkSchedule
from time_tracker.domain.time import MOSCOW_OFFSET, FrozenClock
from time_tracker.reporting.markdown import (
    format_balance,
    format_duration,
    format_schedule_line,
    render_month_report,
)

TZ = timezone(MOSCOW_OFFSET)


def make_interval(
    interval_id: int,
    start: datetime,
    end: datetime | None = None,
) -> WorkInterval:
    moment = start if end is None else end
    return WorkInterval(
        id=interval_id,
        start_at=start,
        end_at=end,
        created_at=start,
        updated_at=moment,
    )


def moscow(
    year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=TZ)


def calculate(intervals, overrides, clock_value):
    clock = FrozenClock(value=clock_value)
    rules = WorkSchedule().rules_for_month(clock_value.strftime("%Y-%m"), overrides)
    return TimeCalculator().calculate_month(
        clock_value.strftime("%Y-%m"), list(intervals), rules, clock.now(), True
    )


DECEMBER_SCENARIO_INTERVALS = (
    make_interval(1, moscow(2026, 12, 1, 9, 0), moscow(2026, 12, 1, 12, 0)),
    make_interval(2, moscow(2026, 12, 1, 13, 0), moscow(2026, 12, 1, 18, 0)),
    make_interval(3, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0)),
    make_interval(4, moscow(2026, 12, 7, 10, 0), moscow(2026, 12, 7, 12, 0)),
    make_interval(5, moscow(2026, 12, 12, 9, 0), moscow(2026, 12, 12, 18, 0)),
)

DECEMBER_SCENARIO_OVERRIDES = (
    CalendarOverride(date(2026, 12, 7), "DAY_OFF", 0, "праздник"),
    CalendarOverride(date(2026, 12, 12), "WORKDAY", 480, None),
)

EXPECTED_DECEMBER_REPORT = """# Отчёт о рабочем времени — декабрь 2026

Сформирован: 13.12.2026 18:30:00 (UTC+03:00, Europe/Moscow)
График: пн–чт 8 ч 00 мин, пт 6 ч 45 мин, сб–вс выходные
Статус: промежуточный отчёт за текущий месяц

## Итоги

| Показатель | Значение |
|---|---:|
| Отработано | 28 ч 00 мин |
| Норма на дату отчёта | 69 ч 30 мин |
| Переработка | 4 ч 00 мин |
| Недоработка | 45 ч 30 мин |
| Баланс | -41 ч 30 мин |
| Дней с записями | 4 |
| Количество исходных интервалов | 5 |

## Детализация по дням

| Дата | Интервалы | Отработано | Норма | Переработка | Недоработка |
|---|---|---:|---:|---:|---:|
| 01.12.2026, вт | 09:00–12:00; 13:00–18:00 | 8 ч 00 мин | 8 ч 00 мин | 0 ч 00 мин | 0 ч 00 мин |
| 02.12.2026, ср | 09:00–18:00 | 9 ч 00 мин | 8 ч 00 мин | 1 ч 00 мин | 0 ч 00 мин |
| 07.12.2026, пн | 10:00–12:00; выходной по исключению | 2 ч 00 мин | 0 ч 00 мин | 2 ч 00 мин | 0 ч 00 мин |
| 12.12.2026, сб | 09:00–18:00; рабочий день по исключению | 9 ч 00 мин | 8 ч 00 мин | 1 ч 00 мин | 0 ч 00 мин |

## Особые условия

- 07.12 — выходной по исключению (праздник); 12.12 — рабочий день с нормой 8 ч 00 мин.
- Рабочие дни без записей: 03.12, 04.12, 08.12, 09.12, 10.12, 11.12.
- Незавершённых интервалов на момент формирования нет.
"""


class TestDurationFormatting:
    def test_exact_seconds_round_half_up_to_nearest_minute(self):
        assert format_duration(30) == "0 ч 01 мин"
        assert format_duration(89) == "0 ч 01 мин"
        assert format_duration(90) == "0 ч 02 мин"
        assert format_duration(91) == "0 ч 02 мин"
        assert format_duration(3600) == "1 ч 00 мин"

    def test_zero_format(self):
        assert format_duration(0) == "0 ч 00 мин"
        assert format_balance(0) == "0 ч 00 мин"

    def test_signed_balance(self):
        assert format_balance(-3630) == "-1 ч 01 мин"
        assert format_balance(-149400) == "-41 ч 30 мин"
        assert format_balance(3600) == "1 ч 00 мин"

    def test_schedule_line(self):
        assert (
            format_schedule_line()
            == "пн–чт 8 ч 00 мин, пт 6 ч 45 мин, сб–вс выходные"
        )


class TestMonthReportRendering:
    def test_full_report_matches_specification(self):
        calculation = calculate(
            DECEMBER_SCENARIO_INTERVALS,
            DECEMBER_SCENARIO_OVERRIDES,
            moscow(2026, 12, 13, 18, 30),
        )
        markdown = render_month_report(calculation)
        assert markdown == EXPECTED_DECEMBER_REPORT

    def test_past_month_is_final(self):
        rules = WorkSchedule().rules_for_month("2026-12", DECEMBER_SCENARIO_OVERRIDES)
        calculation = TimeCalculator().calculate_month(
            "2026-12",
            list(DECEMBER_SCENARIO_INTERVALS),
            rules,
            moscow(2027, 1, 5, 12, 0),
            True,
        )
        markdown = render_month_report(calculation)
        assert "Статус: итоговый отчёт за прошедший месяц" in markdown

    def test_totals_computed_from_exact_seconds(self):
        # Итог считается из точных секунд (27 ч 00 мин 30 с -> 27 ч 01 мин
        # при half-up), а не складывается из округлённых строк дней.
        intervals = (
            make_interval(1, moscow(2026, 12, 1, 9, 0), moscow(2026, 12, 1, 12, 0)),
            make_interval(2, moscow(2026, 12, 1, 13, 0), moscow(2026, 12, 1, 18, 0)),
            make_interval(3, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 17, 0)),
            make_interval(4, moscow(2026, 12, 7, 10, 0), moscow(2026, 12, 7, 12, 0)),
            make_interval(5, moscow(2026, 12, 12, 9, 0), moscow(2026, 12, 12, 18, 0, 30)),
        )
        calculation = calculate(
            intervals, DECEMBER_SCENARIO_OVERRIDES, moscow(2026, 12, 13, 18, 30)
        )
        markdown = render_month_report(calculation)
        assert calculation.worked_seconds == 27 * 3600 + 30
        assert "| Отработано | 27 ч 01 мин |" in markdown

    def test_interval_crossing_midnight_is_marked_without_double_count(self):
        intervals = (
            make_interval(1, moscow(2026, 12, 11, 23, 0), moscow(2026, 12, 12, 1, 0)),
        )
        calculation = calculate(
            intervals, DECEMBER_SCENARIO_OVERRIDES, moscow(2026, 12, 13, 18, 30)
        )
        markdown = render_month_report(calculation)
        assert "| Количество исходных интервалов | 1 |" in markdown
        assert "23:00–00:00 (через полночь)" in markdown
        assert "00:00–01:00 (через полночь)" in markdown
        assert (
            "- Записи через полночь или границу месяца: "
            "#1 (11.12 23:00 – 12.12 01:00)." in markdown
        )

    def test_interval_crossing_month_boundary(self):
        intervals = (
            make_interval(1, moscow(2026, 11, 30, 22, 0), moscow(2026, 12, 1, 2, 0)),
        )
        calculation = calculate(intervals, (), moscow(2026, 12, 3, 12, 0))
        markdown = render_month_report(calculation)
        assert "00:00–02:00 (через полночь)" in markdown
        assert "#1 (30.11 22:00 – 01.12 02:00)" in markdown
        assert calculation.worked_seconds == 2 * 3600

    def test_active_interval_counted_to_cutoff_and_marked(self):
        intervals = (make_interval(1, moscow(2026, 12, 13, 9, 0), None),)
        calculation = calculate(intervals, (), moscow(2026, 12, 13, 18, 30))
        markdown = render_month_report(calculation)
        assert "09:00–… (незавершён)" in markdown
        assert "- Незавершённые интервалы: #1 (начало 09:00 13.12.2026)." in markdown
        assert calculation.worked_seconds == 34200

    def test_excluded_active_interval_listed_in_special_conditions(self):
        intervals = (
            make_interval(1, moscow(2026, 12, 2, 9, 0), moscow(2026, 12, 2, 18, 0)),
            make_interval(2, moscow(2026, 12, 13, 9, 0), None),
        )
        rules = WorkSchedule().rules_for_month("2026-12", ())
        calculation = TimeCalculator().calculate_month(
            "2026-12", list(intervals), rules, moscow(2026, 12, 13, 18, 30), False
        )
        markdown = render_month_report(calculation)
        assert calculation.excluded_active_interval_ids == [2]
        assert calculation.worked_seconds == 9 * 3600
        assert (
            "- Активные интервалы, не учтённые в расчёте: #2." in markdown
        )

    def test_workdays_without_records_listed_when_no_intervals(self):
        calculation = calculate((), (), moscow(2026, 12, 13, 18, 30))
        markdown = render_month_report(calculation)
        assert (
            "- Рабочие дни без записей: 01.12, 02.12, 03.12, 04.12, "
            "07.12, 08.12, 09.12, 10.12, 11.12." in markdown
        )
