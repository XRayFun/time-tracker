"""GUI предпросмотра импорта календаря: запись только после подтверждения."""

from __future__ import annotations

import calendar
import os
from datetime import date
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from time_tracker.application.production_calendar import ProductionCalendar, ProductionDay
from time_tracker.domain.settings import DefaultSchedule
from time_tracker.ui.production_calendar_dialog import (
    ProductionCalendarImportDialog,
    default_import_year,
)


def fixture_calendar() -> ProductionCalendar:
    return ProductionCalendar(
        2027,
        (
            ProductionDay(date(2027, 1, 1), "DAY_OFF"),
            ProductionDay(date(2027, 1, 4), "DAY_OFF"),
            ProductionDay(date(2027, 1, 11), "WORKDAY"),
            ProductionDay(date(2027, 2, 20), "WORKDAY", True),
        ),
        "test source",
    )


class FakeImportClient:
    def __init__(self):
        self.settings = DefaultSchedule.default().to_dict()
        self.by_weekday = {item["weekday"]: item for item in self.settings["days"]}
        self.overrides = {}
        self.puts = []
        self.deletes = []

    def get_default_settings(self):
        return {"version": 1, "schedule": self.settings}

    def calendar_days(self, month: str):
        year, month_number = map(int, month.split("-"))
        result = []
        for day_number in range(1, calendar.monthrange(year, month_number)[1] + 1):
            current = date(year, month_number, day_number)
            iso = current.isoformat()
            template = self.by_weekday[current.weekday()]
            rule = self.overrides.get(
                iso,
                {
                    "kind": template["kind"],
                    "norm_minutes": template["norm_minutes"],
                    "comment": None,
                    "source": "TEMPLATE",
                },
            )
            result.append({"date": iso, **rule})
        return result

    def put_calendar_day(self, value, kind, norm_minutes, comment=None, *, idempotency_key=None):
        self.puts.append((value, kind, norm_minutes, comment, idempotency_key))
        self.overrides[value] = {
            "kind": kind,
            "norm_minutes": norm_minutes,
            "comment": comment,
            "source": "OVERRIDE",
        }
        return {"date": value}

    def delete_calendar_day(self, value):
        self.deletes.append(value)
        self.overrides.pop(value, None)


_DIALOGS = []


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    app.processEvents()


@pytest.fixture(autouse=True)
def cleanup(qapp):
    yield
    for dialog in _DIALOGS:
        dialog.deleteLater()
    _DIALOGS.clear()


def make_dialog(client=None):
    dialog = ProductionCalendarImportDialog(client or FakeImportClient(), 2027)
    _DIALOGS.append(dialog)
    return dialog


def test_site_preview_has_no_writes_and_lists_only_changes(monkeypatch):
    import time_tracker.ui.production_calendar_dialog as ui

    monkeypatch.setattr(ui, "download_consultant_calendar", lambda year: fixture_calendar())
    client = FakeImportClient()
    dialog = make_dialog(client)
    dialog._preview_site()
    assert dialog.plan is not None
    assert len(dialog.plan.changes) == 3
    assert dialog.table.rowCount() == 3
    assert not client.puts
    assert not client.deletes
    assert dialog.btn_apply.isEnabled()
    assert "4 сокращённых" not in dialog.summary.text()
    assert dialog.table.item(0, 0).text() == "01.01.2027"


def test_confirmation_cancel_keeps_all_rules(monkeypatch):
    import time_tracker.ui.production_calendar_dialog as ui

    monkeypatch.setattr(ui, "download_consultant_calendar", lambda year: fixture_calendar())
    monkeypatch.setattr(
        ui.QMessageBox, "question", staticmethod(lambda *args, **kwargs: QMessageBox.No)
    )
    client = FakeImportClient()
    dialog = make_dialog(client)
    dialog._preview_site()
    dialog._apply()
    assert not client.puts
    assert not client.deletes
    assert dialog.result() != QDialog.Accepted


def test_confirmed_apply_uses_api_and_closes_with_accept(monkeypatch):
    import time_tracker.ui.production_calendar_dialog as ui

    monkeypatch.setattr(ui, "download_consultant_calendar", lambda year: fixture_calendar())
    monkeypatch.setattr(
        ui.QMessageBox, "question", staticmethod(lambda *args, **kwargs: QMessageBox.Yes)
    )
    client = FakeImportClient()
    dialog = make_dialog(client)
    dialog._preview_site()
    dialog._apply()
    assert len(client.puts) == 3
    assert all(call[-1].startswith("production-calendar-") for call in client.puts)
    assert dialog.applied_year == 2027
    assert dialog.result() == QDialog.Accepted


def test_existing_redundant_override_is_shown_and_reset_after_confirmation(monkeypatch):
    import time_tracker.ui.production_calendar_dialog as ui

    monkeypatch.setattr(ui, "download_consultant_calendar", lambda year: fixture_calendar())
    monkeypatch.setattr(
        ui.QMessageBox, "question", staticmethod(lambda *args, **kwargs: QMessageBox.Yes)
    )
    client = FakeImportClient()
    client.overrides["2027-01-11"] = {
        "kind": "WORKDAY", "norm_minutes": 400, "comment": "ручное правило", "source": "OVERRIDE",
    }
    dialog = make_dialog(client)
    dialog._preview_site()
    assert dialog.plan.delete_count == 1
    assert "сбросить к шаблону: 1" in dialog.summary.text()
    dialog._apply()
    assert client.deletes == ["2027-01-11"]


def test_parser_error_does_not_enable_apply(monkeypatch):
    import time_tracker.ui.production_calendar_dialog as ui

    def fail(year):
        raise ValueError("неверный источник")

    monkeypatch.setattr(ui, "download_consultant_calendar", fail)
    errors = []
    monkeypatch.setattr(ui.QMessageBox, "critical", staticmethod(lambda *args: errors.append(args)))
    client = FakeImportClient()
    dialog = make_dialog(client)
    dialog._preview_site()
    assert dialog.plan is None
    assert not dialog.btn_apply.isEnabled()
    assert errors
    assert not client.puts


def test_real_file_preview_when_pdf_is_available():
    path = Path(__file__).parents[1] / "dist" / "calendar_2027.pdf"
    if not path.exists():
        pytest.skip("Пользовательский PDF не входит в репозиторий")
    client = FakeImportClient()
    dialog = make_dialog(client)
    dialog.file_edit.setText(str(path))
    dialog._preview_file()
    assert dialog.plan is not None
    assert dialog.plan.calendar.workdays == 247
    assert dialog.plan.calendar.days_off == 118
    assert len(dialog.plan.changes) == 19
    assert not client.puts


def test_next_future_year_is_proposed():
    assert default_import_year(2000) == date.today().year + 1
    assert default_import_year(date.today().year + 5) == date.today().year + 6
