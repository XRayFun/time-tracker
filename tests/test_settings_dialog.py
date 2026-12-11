"""Тесты SettingsDialog: загрузка, сложные правки, валидация, сохранение
(version + Idempotency-Key), отказ backend и частичный успех автозапуска.
Qt offscreen; fake API/autostart/executor — без сети и реестра."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtWidgets import QApplication, QMessageBox, QSpinBox

from time_tracker.ui.api_client import ApiClientError
from time_tracker.ui.main_window import InlineExecutor
from time_tracker.ui.settings_dialog import SettingsDialog

pytestmark = pytest.mark.filterwarnings("ignore")


DEFAULTS = {
    "version": 7,
    "updated_at": "2026-12-03T09:00:00+03:00",
    "schedule": {
        "work_start": "09:00:00",
        "work_end": "18:00:00",
        "lunch_start": "13:00:00",
        "lunch_end": "14:00:00",
        "days": [
            {"weekday": i, "kind": "WORKDAY" if i < 5 else "DAY_OFF",
             "norm_minutes": 480 if i < 4 else 405 if i == 4 else 0}
            for i in range(7)
        ],
    },
}


class FakeSettingsClient:
    def __init__(self, defaults: dict | None = None) -> None:
        self._defaults = defaults
        self.put_calls: list[dict] = []
        self.fail_get = False
        self.fail_put: ApiClientError | None = None
        self.saved_version: int | None = None

    def get_default_settings(self) -> dict:
        if self.fail_get:
            raise ApiClientError("Backend недоступен", code="BACKEND_UNAVAILABLE")
        return self._defaults

    def put_default_settings(self, schedule: dict, version: int, *, idempotency_key: str | None = None) -> dict:
        call = {"schedule": schedule, "version": version, "key": idempotency_key}
        self.put_calls.append(call)
        if self.fail_put is not None:
            raise self.fail_put
        self.saved_version = version + 1
        return {"version": version + 1}


class FakeAutostart:
    def __init__(self, enabled: bool = False, fail: bool = False) -> None:
        self.enabled = enabled
        self.fail = fail
        self.calls: list[bool] = []
        self.minimizations: list[bool] = []

    def is_enabled(self) -> bool:
        return self.enabled

    def set_enabled(self, value: bool, *, minimized: bool | None = None) -> bool:
        self.calls.append(value)
        if minimized is not None:
            self.minimizations.append(minimized)
        if self.fail:
            raise RuntimeError("реестр недоступен")
        self.enabled = value
        return True


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def silence_message_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: None))


def make_dialog(client=None, autostart=None) -> SettingsDialog:
    client = client or FakeSettingsClient(DEFAULTS)
    dialog = SettingsDialog(
        client, InlineExecutor(), autostart=autostart or FakeAutostart()
    )
    return dialog


def test_load_populates_controls(qapp) -> None:
    dialog = make_dialog()
    assert dialog.work_start.time().toString("HH:mm:ss") == "09:00:00"
    assert dialog.work_end.time().toString("HH:mm:ss") == "18:00:00"
    assert dialog.lunch_start.time().toString("HH:mm:ss") == "13:00:00"
    assert dialog.lunch_end.time().toString("HH:mm:ss") == "14:00:00"
    assert [c.isChecked() for c in dialog.day_checks] == [True] * 5 + [False] * 2
    norms = [s.value() for s in dialog.day_norms]
    assert norms == [480, 480, 480, 480, 405, 0, 0]
    assert dialog._version == 7
    assert dialog.totals_label.text().startswith("Норма за неделю: 38 ч 45 мин")


def test_load_failure_disables_controls(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    client.fail_get = True
    dialog = SettingsDialog(client, InlineExecutor(), autostart=FakeAutostart())
    assert not dialog.work_start.isEnabled()
    assert not _ok_button(dialog).isEnabled()
    assert "не удалось загрузить" in dialog.error_label.text().lower()


def _ok_button(dialog: SettingsDialog):
    from PySide6.QtWidgets import QDialogButtonBox
    return dialog._buttons.button(QDialogButtonBox.Ok)


def test_checkbox_off_disables_norm_and_zeroes_it(qapp) -> None:
    dialog = make_dialog()
    spin = dialog.day_norms[0]
    assert spin.isEnabled()
    dialog.day_checks[0].setChecked(False)
    assert not spin.isEnabled()
    assert spin.value() == 0
    dialog.day_checks[0].setChecked(True)
    assert spin.isEnabled()


def test_complex_edits_save_payload_includes_version_and_key(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    dialog = make_dialog(client=client)
    dialog.work_start.setTime(dialog.work_start.time().addSecs(1800))  # 09:30
    dialog.lunch_end.setTime(dialog.lunch_start.time().addSecs(3600))  # 14:00
    dialog.day_checks[5].setChecked(True)
    dialog.day_norms[5].setValue(240)
    dialog.day_checks[4].setChecked(False)  # пятница -> выходной
    saved: list[dict] = []
    dialog.settings_saved.connect(saved.append)

    dialog.save()

    assert len(client.put_calls) == 1
    call = client.put_calls[0]
    assert call["version"] == 7
    assert call["key"]  # Idempotency-Key сгенерирован (uuid)
    schedule = call["schedule"]
    assert schedule["work_start"] == "09:30:00"
    assert schedule["lunch_start"] == "13:00:00"
    assert schedule["lunch_end"] == "14:00:00"
    assert len(schedule["days"]) == 7
    assert schedule["days"][5] == {"weekday": 5, "kind": "WORKDAY", "norm_minutes": 240}
    assert schedule["days"][4] == {"weekday": 4, "kind": "DAY_OFF", "norm_minutes": 0}
    assert saved and saved[0] == schedule
    assert dialog.result() == dialog.DialogCode.Accepted


def test_zero_norm_on_workday_blocks_save(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    dialog = make_dialog(client=client)
    dialog.day_norms[0].setValue(0)
    dialog.save()
    assert client.put_calls == []
    assert not dialog.result()  # QDialog.Accepted == 1, reject/пустой result


def test_invalid_lunch_range_blocks_save(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    dialog = make_dialog(client=client)
    dialog.lunch_start.setTime(dialog.lunch_end.time().addSecs(600))
    dialog.save()
    assert client.put_calls == []


def test_backend_failure_shows_error_no_fake_success(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    client.fail_put = ApiClientError("Конфликт версии", code="VERSION_CONFLICT", status=422)
    dialog = make_dialog(client=client)
    dialog.save()
    assert len(client.put_calls) == 1
    assert dialog.result() != dialog.DialogCode.Accepted
    assert "422" in _status_text(dialog) or "VERSION_CONFLICT" in dialog.error_label.text()
    # Повторное сохранение после ошибки снова доступно.
    assert _ok_button(dialog).isEnabled()


def _status_text(dialog: SettingsDialog) -> str:
    return getattr(dialog.error_label, "text", lambda: "")()


def test_save_success_applies_autostart_toggle(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    autostart = FakeAutostart(enabled=False)
    dialog = make_dialog(client=client, autostart=autostart)
    dialog.autostart_check.setChecked(True)
    dialog.save()
    assert autostart.calls == [True]
    assert dialog.autostart_check.isChecked() is True
    assert dialog.result() == dialog.DialogCode.Accepted


def test_autostart_uncheck_on_save_disables(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    autostart = FakeAutostart(enabled=True)
    dialog = make_dialog(client=client, autostart=autostart)
    assert dialog.autostart_check.isChecked() is True
    dialog.autostart_check.setChecked(False)
    dialog.save()
    assert autostart.calls == [False]


def test_autostart_failure_reports_partial_success_and_readback(qapp) -> None:
    client = FakeSettingsClient(DEFAULTS)
    autostart = FakeAutostart(enabled=False, fail=True)
    dialog = make_dialog(client=client, autostart=autostart)
    dialog.autostart_check.setChecked(True)
    dialog.save()
    # График сохранён (PUT выполнен), сигнал сохранения выдан.
    assert len(client.put_calls) == 1
    # Чекбокс возвращён к фактическому состоянию (readback False).
    assert dialog.autostart_check.isChecked() is False


def test_control_ranges_smoke(qapp) -> None:
    dialog = make_dialog()
    spin = dialog.day_norms[0]
    assert isinstance(spin, QSpinBox)
    assert spin.minimum() == 0 and spin.maximum() == 1440
    assert dialog.work_start.displayFormat() == "HH:mm:ss"
    assert dialog.windowTitle() == "Настройки"


def test_audit_button_is_bottom_left_and_opens_read_only_view(qapp, monkeypatch) -> None:
    dialog = make_dialog()
    opened: list[tuple] = []

    class FakeAuditDialog:
        def __init__(self, client, executor, *, parent=None):
            opened.append((client, executor, parent))

        def exec(self) -> int:
            return 0

    monkeypatch.setattr("time_tracker.ui.settings_dialog.AuditDialog", FakeAuditDialog)
    bottom_row = dialog.layout().itemAt(dialog.layout().count() - 1)
    assert bottom_row.itemAt(0).widget() is dialog.audit_button
    assert bottom_row.itemAt(bottom_row.count() - 1).widget() is dialog._buttons
    assert dialog.audit_button.text() == "Журнал изменений…"
    dialog.audit_button.click()
    assert opened == [(dialog.client, dialog.executor, dialog)]
    dialog.close()
