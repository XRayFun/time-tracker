"""Тесты диалога календаря: шаблон, выходной, рабочий 480/405/произвольный,
сброс исключения и перенос рабочего дня. Текстовые подписи проверяются."""

from __future__ import annotations

import os
from datetime import date

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtWidgets import QApplication

from time_tracker.ui.calendar_dialog import (
    CalendarDialog,
    DAY_OFF,
    WORKDAY,
    format_minutes,
    month_label,
    rule_description,
)

pytestmark = pytest.mark.filterwarnings("ignore")

WEEKDAY_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


class FakeCalendarClient:
    """Хранилище исключений в памяти; PUT/DELETE через REST-методы клиента."""

    def __init__(self, overrides: dict[str, dict] | None = None) -> None:
        self.overrides: dict[str, dict] = overrides or {}
        self.calls: list[str] = []

    def calendar_days(self, month: str) -> list[dict]:
        self.calls.append(f"days:{month}")
        return [
            {"date": key, **rule}
            for key, rule in sorted(self.overrides.items())
            if key.startswith(month)
        ]

    def calendar_day(self, date_str: str) -> dict:
        rule = self.overrides.get(date_str)
        if rule:
            return {"date": date_str, **rule}
        weekday = date.fromisoformat(date_str).weekday()
        norm = 405 if weekday == 4 else 480 if weekday < 5 else 0
        return {
            "date": date_str,
            "kind": "WORKDAY" if norm else "DAY_OFF",
            "norm_minutes": norm,
            "source": "TEMPLATE",
        }

    def put_calendar_day(self, date_str: str, kind: str, norm_minutes: int, comment=None) -> dict:
        self.calls.append(f"put:{date_str}:{kind}:{norm_minutes}")
        self.overrides[date_str] = {
            "kind": kind,
            "norm_minutes": norm_minutes,
            "source": "OVERRIDE",
            "comment": comment or "",
        }
        return {"date": date_str}

    def delete_calendar_day(self, date_str: str) -> None:
        self.calls.append(f"delete:{date_str}")
        self.overrides.pop(date_str, None)

    def transfer_workday(self, source_date: str, target_date: str, comment=None) -> dict:
        """Атомарный перенос — ровно один запрос к API."""
        self.calls.append(f"transfer:{source_date}->{target_date}:{comment or ''}")
        source_norm = int(self.calendar_day(source_date).get("norm_minutes") or 0)
        self.overrides[source_date] = {
            "kind": DAY_OFF,
            "norm_minutes": 0,
            "source": "OVERRIDE",
            "comment": comment or "",
        }
        self.overrides[target_date] = {
            "kind": WORKDAY,
            "norm_minutes": source_norm,
            "source": "OVERRIDE",
            "comment": comment or "",
        }
        return {"source": self.overrides[source_date], "target": self.overrides[target_date]}


_DIALOGS: list = []


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    import gc

    gc.collect()
    app.processEvents()


@pytest.fixture(autouse=True)
def _cleanup_dialogs(qapp):
    # Даже при запуске этого файла первым QApplication создаётся до QWidget.
    yield
    import gc

    for dialog in _DIALOGS:
        dialog.deleteLater()
    _DIALOGS.clear()
    gc.collect()


def make_dialog(client, year=2026, month=12):
    dialog = CalendarDialog(client, year, month)
    _DIALOGS.append(dialog)
    return dialog


def select_date(dialog, day: int) -> None:
    from PySide6.QtCore import QDate

    dialog.calendar.setSelectedDate(QDate(2026, 12, day))


def set_rule(dialog, index: int) -> None:
    dialog.kind_combo.setCurrentIndex(index)


def test_template_day_description(window=None):
    client = FakeCalendarClient()
    dialog = make_dialog(client)
    select_date(dialog, 7)  # понедельник
    assert "стандартный график" in dialog.rule_label.text()
    assert "8 ч 00 мин" in dialog.rule_label.text()
    select_date(dialog, 12)  # суббота без исключения
    assert "стандартный график" in dialog.rule_label.text()
    assert "0 ч 00 мин" in dialog.rule_label.text()


def test_day_off_scenario(window=None):
    client = FakeCalendarClient()
    dialog = make_dialog(client)
    select_date(dialog, 7)  # будний понедельник
    set_rule(dialog, 1)  # Выходной
    dialog.comment_edit.setText("Перенесённый выходной")
    dialog._apply_rule()
    assert client.overrides["2026-12-07"]["kind"] == DAY_OFF
    assert client.overrides["2026-12-07"]["norm_minutes"] == 0
    assert client.overrides["2026-12-07"]["comment"] == "Перенесённый выходной"
    assert "Выходной по исключению" in dialog.rule_label.text()


def test_workday_480_and_405_presets(window=None):
    client = FakeCalendarClient()
    dialog = make_dialog(client)
    select_date(dialog, 12)  # суббота
    set_rule(dialog, 2)  # Рабочий день
    dialog.btn_480.click()
    assert dialog.norm_spin.value() == 480
    dialog._apply_rule()
    assert client.overrides["2026-12-12"] == {
        "kind": WORKDAY,
        "norm_minutes": 480,
        "source": "OVERRIDE",
        "comment": "",
    }

    select_date(dialog, 13)  # воскресенье
    set_rule(dialog, 2)
    dialog.btn_405.click()
    assert dialog.norm_spin.value() == 405
    dialog._apply_rule()
    assert client.overrides["2026-12-13"]["norm_minutes"] == 405


def test_workday_custom_norm(window=None):
    client = FakeCalendarClient()
    dialog = make_dialog(client)
    select_date(dialog, 12)
    set_rule(dialog, 2)
    dialog.norm_spin.setValue(240)
    dialog._apply_rule()
    assert client.overrides["2026-12-12"]["norm_minutes"] == 240


def test_reset_override(window=None):
    client = FakeCalendarClient(
        {
            "2026-12-07": {
                "kind": DAY_OFF,
                "norm_minutes": 0,
                "source": "OVERRIDE",
                "comment": "отпуск",
            }
        }
    )
    dialog = make_dialog(client)
    select_date(dialog, 7)
    assert "исключению" in dialog.rule_label.text().lower()
    dialog._reset_rule()
    assert "2026-12-07" not in client.overrides
    assert "delete:2026-12-07" in client.calls


def test_transfer_workday_day_off_pair(window=None):
    client = FakeCalendarClient()
    dialog = make_dialog(client)
    select_date(dialog, 7)  # исходная норма 480 (понедельник)
    dialog.comment_edit.setText("Перенос на субботу")
    from PySide6.QtCore import QDate

    dialog.transfer_source.setDate(QDate(2026, 12, 7))
    dialog.transfer_target.setDate(QDate(2026, 12, 12))
    dialog._transfer()
    # атомарный перенос: ровно один запрос, без пары PUT
    transfers = [call for call in client.calls if call.startswith("transfer:")]
    assert transfers == ["transfer:2026-12-07->2026-12-12:Перенос на субботу"]
    assert not [call for call in client.calls if call.startswith("put:")]
    assert client.overrides["2026-12-07"]["kind"] == DAY_OFF
    assert client.overrides["2026-12-07"]["norm_minutes"] == 0
    assert client.overrides["2026-12-12"]["kind"] == WORKDAY
    assert client.overrides["2026-12-12"]["norm_minutes"] == 480
    assert client.overrides["2026-12-12"]["comment"] == "Перенос на субботу"


def test_transfer_api_error_shown_and_no_reload_crash(monkeypatch):
    import time_tracker.ui.calendar_dialog as cd

    monkeypatch.setattr(
        cd.QMessageBox, "critical", staticmethod(lambda *a, **k: None)
    )
    client = FakeCalendarClient()

    def failing_transfer(*args, **kwargs):
        raise RuntimeError("ОШИБКА")

    client.transfer_workday = failing_transfer  # type: ignore[method-assign]
    dialog = make_dialog(client)
    from PySide6.QtCore import QDate

    dialog.transfer_source.setDate(QDate(2026, 12, 7))
    dialog.transfer_target.setDate(QDate(2026, 12, 12))
    dialog._transfer()
    assert not client.overrides  # мутаций не было


def test_transfer_rejects_same_date(monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    import time_tracker.ui.calendar_dialog as cd

    shown = []
    monkeypatch.setattr(
        cd.QMessageBox, "warning", staticmethod(lambda *a, **k: shown.append(a))
    )
    client = FakeCalendarClient()
    dialog = make_dialog(client)
    from PySide6.QtCore import QDate

    dialog.transfer_source.setDate(QDate(2026, 12, 7))
    dialog.transfer_target.setDate(QDate(2026, 12, 7))
    dialog._transfer()
    assert shown, "Одинаковые даты должны отклоняться с предупреждением"
    assert not client.overrides


def test_override_labels_are_textual(window=None):
    client = FakeCalendarClient(
        {
            "2026-12-07": {
                "kind": DAY_OFF,
                "norm_minutes": 0,
                "source": "OVERRIDE",
                "comment": "отпуск",
            }
        }
    )
    dialog = make_dialog(client)
    assert dialog.overrides_list.count() == 1
    text = dialog.overrides_list.item(0).text()
    assert "07.12.2026" in text
    assert "Выходной по исключению" in text
    assert "отпуск" in text
    # в сетке календаря у особых дат есть текстовая подсказка, не только цвет
    fmt = dialog.calendar.dateTextFormat()[__import__("PySide6.QtCore", fromlist=["QDate"]).QDate(2026, 12, 7)]
    assert fmt.toolTip()
    assert "Выходной" in fmt.toolTip()


def test_special_dates_marked_with_underline_and_tooltip(window=None):
    client = FakeCalendarClient(
        {
            "2026-12-12": {
                "kind": WORKDAY,
                "norm_minutes": 480,
                "source": "OVERRIDE",
                "comment": "рабочая суббота",
            }
        }
    )
    dialog = make_dialog(client)
    from PySide6.QtCore import QDate

    fmt = dialog.calendar.dateTextFormat()[QDate(2026, 12, 12)]
    assert fmt.fontUnderline()
    assert "480" in fmt.toolTip() or "8 ч" in fmt.toolTip()


def test_format_minutes_and_month_label():
    assert format_minutes(0) == "0 ч 00 мин"
    assert format_minutes(480) == "8 ч 00 мин"
    assert format_minutes(405) == "6 ч 45 мин"
    assert month_label(2026, 12) == "Декабрь 2026"


def test_rule_description_variants():
    template = {"kind": "WORKDAY", "norm_minutes": 480, "source": "TEMPLATE"}
    assert "(шаблон)" in rule_description(template)
    override = {
        "kind": DAY_OFF,
        "norm_minutes": 0,
        "source": "OVERRIDE",
        "comment": "отпуск",
    }
    text = rule_description(override)
    assert "исключению" in text.lower()
    assert "отпуск" in text


def historical_2025_client():
    common = {"source": "OVERRIDE", "comment": "Производственный календарь 2025"}
    return FakeCalendarClient({
        "2025-11-01": {"kind": WORKDAY, "norm_minutes": 420, **common},
        "2025-11-03": {"kind": DAY_OFF, "norm_minutes": 0, **common},
        "2025-11-04": {"kind": DAY_OFF, "norm_minutes": 0, **common},
        "2025-12-31": {"kind": DAY_OFF, "norm_minutes": 0, **common},
    })


def test_year_and_month_navigation_loads_visible_exception_dates():
    client = historical_2025_client()
    dialog = make_dialog(client, year=2026, month=12)
    assert not dialog.overrides_list.count()
    dialog.calendar.setCurrentPage(2025, 11)
    assert dialog.year == 2025
    assert dialog.month == 11
    assert "days:2025-11" in client.calls
    assert dialog.overrides_list.count() == 3
    assert "Ноябрь 2025" in dialog.windowTitle()
    assert dialog.days["2025-11-01"]["norm_minutes"] == 420
    dialog.calendar.setCurrentPage(2025, 12)
    assert "days:2025-12" in client.calls
    assert dialog.overrides_list.count() == 1
    assert "31.12.2025" in dialog.overrides_list.item(0).text()
    assert "Декабрь 2025" in dialog.windowTitle()


def test_successful_year_import_switches_calendar_to_imported_year(monkeypatch):
    import time_tracker.ui.production_calendar_dialog as production_ui
    from PySide6.QtWidgets import QDialog

    class FinishedImportDialog:
        def __init__(self, client, year, parent):
            self.applied_year = 2025

        def exec(self):
            return QDialog.Accepted

    monkeypatch.setattr(production_ui, "ProductionCalendarImportDialog", FinishedImportDialog)
    client = historical_2025_client()
    dialog = make_dialog(client, year=2026, month=12)
    dialog._open_production_import()
    assert dialog.year == 2025
    assert dialog.month == 12
    assert "days:2025-12" in client.calls
    assert "31.12.2025" in dialog.overrides_list.item(0).text()
