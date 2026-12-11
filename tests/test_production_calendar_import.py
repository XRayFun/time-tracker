"""Парсинг и план импорта производственного календаря без записи в runtime."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from time_tracker.application.production_calendar import (
    CalendarImportError,
    ProductionCalendar,
    ProductionDay,
    _pdf_month_days,
    apply_import_plan,
    build_import_plan,
    load_calendar_file,
    parse_consultant_html,
)
from time_tracker.domain.settings import DefaultSchedule

YEAR = 2027
HOLIDAY_WEEKDAYS = {
    date(YEAR, 1, day) for day in (1, 4, 5, 6, 7, 8)
} | {
    date(YEAR, 2, 22), date(YEAR, 2, 23), date(YEAR, 3, 8),
    date(YEAR, 5, 3), date(YEAR, 5, 10), date(YEAR, 6, 14),
    date(YEAR, 11, 4), date(YEAR, 11, 5), date(YEAR, 12, 31),
}
SHORTENED = {
    date(YEAR, 2, 20), date(YEAR, 4, 30), date(YEAR, 6, 11), date(YEAR, 11, 3),
}
MONTHS = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)


def source_days(year: int = YEAR) -> list[ProductionDay]:
    result = []
    current = date(year, 1, 1)
    while current.year == year:
        day_off = current.weekday() >= 5 or current in HOLIDAY_WEEKDAYS
        # Рабочая суббота 20 февраля — исключение из обычного шаблона.
        if current == date(2027, 2, 20):
            day_off = False
        result.append(
            ProductionDay(current, "DAY_OFF" if day_off else "WORKDAY", current in SHORTENED)
        )
        current += timedelta(days=1)
    return result


def source_calendar() -> ProductionCalendar:
    return ProductionCalendar(YEAR, tuple(source_days()), "test fixture")


def html_fixture() -> str:
    tables = []
    for month, name in enumerate(MONTHS, 1):
        cells = []
        for item in source_days():
            if item.day.month != month:
                continue
            classes = []
            if item.kind == "DAY_OFF":
                classes.append("holiday weekend")
            if item.shortened:
                classes.append("preholiday")
            marker = "*" if item.shortened else ""
            cells.append(f'<td class="{" ".join(classes)}">{item.day.day}{marker}</td>')
        tables.append(
            f'<table class="cal"><tr><th class="month">{name}</th></tr>'
            f'<tr>{"".join(cells)}<td class="inactively">&nbsp;</td></tr></table>'
        )
    return (
        f"<html><body><h1>Производственный календарь на {YEAR} год</h1>"
        + "".join(tables)
        + f"<p>Кол-во дней за {YEAR} год<br>календарных — 365<br>"
        "рабочие дни — 247<br>выходных/праздничных — 118</p></body></html>"
    )


def current_template_rules(settings: dict | None = None) -> list[dict]:
    schedule = (settings or DefaultSchedule.default().to_dict())["days"]
    by_weekday = {item["weekday"]: item for item in schedule}
    return [
        {
            "date": item.day.isoformat(),
            "kind": by_weekday[item.day.weekday()]["kind"],
            "norm_minutes": by_weekday[item.day.weekday()]["norm_minutes"],
            "comment": None,
            "source": "TEMPLATE",
        }
        for item in source_days()
    ]


def test_html_parser_reads_official_statuses_and_totals():
    result = parse_consultant_html(html_fixture(), YEAR)
    assert len(result.days) == 365
    assert result.workdays == 247
    assert result.days_off == 118
    assert result.shortened_days == 4
    assert result.days[0].kind == "DAY_OFF"
    feb20 = next(item for item in result.days if item.day == date(2027, 2, 20))
    assert feb20.kind == "WORKDAY"
    assert feb20.shortened
    assert result.days == tuple(source_days())


def test_html_parser_rejects_mismatch_with_published_totals():
    broken = html_fixture().replace("рабочие дни — 247", "рабочие дни — 246")
    with pytest.raises(CalendarImportError, match="проверку итогов"):
        parse_consultant_html(broken, YEAR)


def test_html_parser_rejects_missing_day():
    broken = html_fixture().replace('<td class="">11</td>', '<td class="inactively">&nbsp;</td>', 1)
    with pytest.raises(CalendarImportError, match="Календарь неполный"):
        parse_consultant_html(broken, YEAR)


def test_html_parser_rejects_wrong_year():
    with pytest.raises(CalendarImportError, match="заголовок"):
        parse_consultant_html(html_fixture(), 2028)


def test_pdf_glyphs_preserve_red_days_and_preholiday_star():
    def char(text: str, x: float, color):
        return SimpleNamespace(
            x0=x,
            x1=x + 5,
            get_text=lambda: text,
            graphicstate=SimpleNamespace(ncolor=color),
        )

    # Субботы февраля: 6, 13, рабочая 20*, 27.
    glyphs = []
    x = 0.0
    for text, color in (
        ("6", (1.0, 0.0, 0.0)), ("1", (1.0, 0.0, 0.0)), ("3", (1.0, 0.0, 0.0)),
        ("2", 0.0), ("0", 0.0), ("*", 0.0), ("2", (1.0, 0.0, 0.0)), ("7", (1.0, 0.0, 0.0)),
    ):
        glyphs.append(char(text, x, color))
        x += 15.0
    result = _pdf_month_days(glyphs, year=2027, month=2, weekday=5)
    assert [item.kind for item in result] == ["DAY_OFF", "DAY_OFF", "WORKDAY", "DAY_OFF"]
    assert [item.shortened for item in result] == [False, False, True, False]


def test_pdf_layout_parser_rejects_unexpected_glyphs():
    with pytest.raises(CalendarImportError):
        _pdf_month_days([], year=2027, month=2, weekday=5)


def test_real_pdf_matches_html_when_supplied_file_is_available():
    path = Path(__file__).parents[1] / "dist" / "calendar_2027.pdf"
    if not path.exists():
        pytest.skip("Локальный пользовательский PDF не входит в репозиторий")
    result = load_calendar_file(path, YEAR)
    assert result.days == parse_consultant_html(html_fixture(), YEAR).days


def test_plan_contains_only_differences_from_profile():
    plan = build_import_plan(
        source_calendar(), current_template_rules(), DefaultSchedule.default().to_dict()
    )
    assert len(plan.changes) == 19
    assert plan.delete_count == 0
    by_date = {change.day: change for change in plan.changes}
    assert by_date[date(2027, 1, 1)].norm_minutes == 0
    assert by_date[date(2027, 2, 20)].norm_minutes == 420  # 480 - 60 на рабочей субботе
    assert by_date[date(2027, 6, 11)].norm_minutes == 345  # обычная пятница 405 - 60
    assert by_date[date(2027, 4, 30)].norm_minutes == 345  # предпраздничная пятница
    assert date(2027, 1, 11) not in by_date  # обычный будний день остаётся шаблонным


def test_plan_is_idempotent_and_resets_conflicting_redundant_override():
    settings = DefaultSchedule.default().to_dict()
    first = build_import_plan(source_calendar(), current_template_rules(settings), settings)
    current = {}
    for change in first.changes:
        current[change.day.isoformat()] = {
            "date": change.day.isoformat(),
            "kind": change.kind,
            "norm_minutes": change.norm_minutes,
            "comment": change.comment,
            "source": "OVERRIDE",
        }
    current["2027-01-11"] = {
        "date": "2027-01-11", "kind": "WORKDAY", "norm_minutes": 400,
        "comment": "ручная правка", "source": "OVERRIDE",
    }
    second = build_import_plan(source_calendar(), list(current.values()), settings)
    assert len(second.changes) == 1
    reset = second.changes[0]
    assert reset.day == date(2027, 1, 11)
    assert reset.action == "DELETE"
    assert reset.norm_minutes == 480


def test_apply_uses_deterministic_idempotency_keys_and_existing_api():
    settings = DefaultSchedule.default().to_dict()
    plan = build_import_plan(source_calendar(), current_template_rules(settings), settings)

    class Client:
        def __init__(self):
            self.puts = []
            self.deletes = []

        def put_calendar_day(self, *args, **kwargs):
            self.puts.append((args, kwargs))

        def delete_calendar_day(self, value):
            self.deletes.append(value)

    client = Client()
    assert apply_import_plan(client, plan) == len(plan.changes) == len(client.puts)
    keys = [call[1]["idempotency_key"] for call in client.puts]
    assert len(keys) == len(set(keys))
    assert all(key.startswith("production-calendar-") for key in keys)
    assert not client.deletes


def test_shortened_day_cannot_be_day_off():
    with pytest.raises(CalendarImportError):
        ProductionDay(date(2027, 1, 1), "DAY_OFF", True)
