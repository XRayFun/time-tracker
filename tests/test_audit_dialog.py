"""AuditDialog: пагинация 100, выбор записи и полный безопасный CSV."""

from __future__ import annotations

import csv
import json
import os
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QAbstractItemView, QApplication, QFileDialog, QMessageBox

from time_tracker.ui.audit_dialog import AuditDialog, CSV_FIELDS
from time_tracker.ui.main_window import InlineExecutor


class FakeAuditClient:
    def __init__(self, count: int = 250) -> None:
        self.events = [_event(index) for index in range(count, 0, -1)]
        self.calls: list[dict[str, Any]] = []
        self.fail_list = False
        self.fail_export = False

    def audit_events(
        self, *, limit: int = 100, offset: int = 0, before_id: int | None = None
    ) -> dict[str, Any]:
        if self.fail_list or (self.fail_export and limit == 500):
            raise RuntimeError("Backend недоступен")
        self.calls.append({"limit": limit, "offset": offset, "before_id": before_id})
        filtered = [
            event for event in self.events if before_id is None or event["event_id"] < before_id
        ]
        return {"items": filtered[offset : offset + limit], "total": len(filtered), "limit": limit, "offset": offset}


def _event(index: int) -> dict[str, Any]:
    return {
        "event_id": index,
        "occurred_at": f"2026-12-09T03:{index % 60:02d}:00+03:00",
        "actor": "external_api",
        "user_agent": "=cmd" if index == 1 else "agent/1.0",
        "method": "POST",
        "action": "POST /api/v1/intervals",
        "path": "/api/v1/intervals",
        "entity_type": "intervals",
        "entity_id": f"interval_id={index}",
        "outcome": "SUCCESS",
        "response_status": 201,
        "error_code": None,
        "request": {"comment": f"Задача {index}"},
        "response": {"id": index},
        "idempotency_key_hash": None,
        "request_hash": f"{index:064x}",
        "previous_hash": "0" * 64,
        "entry_hash": f"{index:064x}",
    }


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_page_size_is_exactly_100_and_navigation_works(qapp) -> None:
    client = FakeAuditClient(250)
    dialog = AuditDialog(client, InlineExecutor())
    assert dialog.table.rowCount() == 100
    assert dialog.table.columnCount() == 8
    assert "1–100 из 250" in dialog.info_label.text()
    assert not dialog.prev_button.isEnabled()
    assert dialog.next_button.isEnabled()
    assert all(call["limit"] == 100 for call in client.calls)

    details = json.loads(dialog.details.toPlainText())
    assert details["event_id"] == 250
    assert details["request"] == {"comment": "Задача 250"}

    dialog.next_button.click()
    assert dialog._offset == 100
    assert dialog.table.rowCount() == 100
    assert "101–200 из 250" in dialog.info_label.text()
    dialog.next_button.click()
    assert dialog.table.rowCount() == 50
    assert "201–250 из 250" in dialog.info_label.text()
    assert not dialog.next_button.isEnabled()
    dialog.prev_button.click()
    assert dialog._offset == 100
    assert dialog.table.rowCount() == 100
    dialog.close()


def test_load_error_is_visible_and_view_stays_read_only(qapp) -> None:
    client = FakeAuditClient(0)
    client.fail_list = True
    dialog = AuditDialog(client, InlineExecutor())
    assert "Не удалось загрузить журнал" in dialog.error_label.text()
    assert dialog.table.editTriggers() == QAbstractItemView.NoEditTriggers
    assert dialog.details.isReadOnly()
    assert dialog.refresh_button.isEnabled()
    dialog.close()


def test_export_fetches_every_page_and_writes_utf8_csv(qapp, monkeypatch, tmp_path) -> None:
    client = FakeAuditClient(700)
    dialog = AuditDialog(client, InlineExecutor())
    target = tmp_path / "audit.csv"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *args, **kwargs: (str(target), "CSV (*.csv)")),
    )
    messages: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        staticmethod(lambda *args: messages.append(str(args[-1]))),
    )

    dialog.export_csv()

    assert target.is_file()
    export_calls = [call for call in client.calls if call["limit"] == 500]
    assert len(export_calls) == 2
    assert export_calls[0]["before_id"] is None
    assert export_calls[1]["before_id"] == 201
    assert not dialog._export_in_flight
    assert messages == ["Экспортировано записей: 700"]

    with target.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 700
    assert tuple(rows[0]) == CSV_FIELDS
    assert rows[-1]["user_agent"] == "'=cmd"
    assert json.loads(rows[-1]["request"]) == {"comment": "Задача 1"}
    assert [path.name for path in tmp_path.iterdir()] == ["audit.csv"]
    dialog.close()


def test_export_failure_does_not_fake_success_or_leave_temp_file(qapp, monkeypatch, tmp_path) -> None:
    client = FakeAuditClient(1)
    client.fail_export = True
    dialog = AuditDialog(client, InlineExecutor())
    target = tmp_path / "audit.csv"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *args, **kwargs: (str(target), "CSV (*.csv)")),
    )
    dialog.export_csv()
    assert "Не удалось экспортировать журнал" in dialog.error_label.text()
    assert not dialog._export_in_flight
    assert list(tmp_path.iterdir()) == []
    dialog.close()


def test_export_cancel_does_not_fetch_or_write(qapp, monkeypatch) -> None:
    client = FakeAuditClient(1)
    dialog = AuditDialog(client, InlineExecutor())
    initial_calls = len(client.calls)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *args: ("", "")))
    dialog.export_csv()
    assert len(client.calls) == initial_calls
    assert not dialog._export_in_flight
    dialog.close()
