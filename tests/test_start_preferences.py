from __future__ import annotations

from copy import deepcopy

import pytest
from dataclasses import replace

from time_tracker.api.settings_schemas import SettingsPutBody
from time_tracker.domain.errors import ValidationError
from time_tracker.domain.settings import DefaultSchedule
from time_tracker.ui.__main__ import start_minimized_from_settings
from time_tracker.ui.autostart import AutostartController, VALUE_NAME
from time_tracker.ui.main_window import InlineExecutor
from time_tracker.ui.settings_dialog import SettingsDialog
from time_tracker.ui.__main__ import minimized_start_requested
from PySide6.QtWidgets import QApplication, QGroupBox, QLabel


class MemoryStore:
    def __init__(self) -> None:
        self.values = {}

    def get(self, name):
        return self.values.get(name)

    def set(self, name, value):
        self.values[name] = value

    def delete(self, name):
        self.values.pop(name, None)


class FakeSettingsClient:
    def __init__(self, defaults):
        self.defaults = deepcopy(defaults)
        self.calls = []
        self.saved = None

    def get_default_settings(self):
        return deepcopy(self.defaults)

    def put_default_settings(self, schedule, version, *, idempotency_key=None):
        self.calls.append((schedule, version, idempotency_key))
        self.saved = {"version": version + 1, "schedule": schedule}
        return deepcopy(self.saved)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_start_minimized_is_backward_compatible_and_validated() -> None:
    legacy = DefaultSchedule.default().to_dict()
    assert legacy["start_minimized"] is True
    legacy.pop("start_minimized")
    assert DefaultSchedule.from_dict(legacy).start_minimized is True

    profile = replace(DefaultSchedule.default(), start_minimized=False)
    assert DefaultSchedule.from_dict(profile.to_dict()).start_minimized is False
    body_model = SettingsPutBody(version=3, schedule=profile.to_dict())
    assert body_model.schedule.start_minimized is False
    assert body_model.model_dump()["schedule"]["start_minimized"] is False

    legacy["start_minimized"] = 1
    with pytest.raises(ValidationError) as exc:
        DefaultSchedule.from_dict(legacy)
    assert exc.value.code == "INVALID_START_MINIMIZED"


def test_profile_controls_start_visibility_for_next_launch() -> None:
    assert start_minimized_from_settings({"schedule": {"start_minimized": True}}) is True
    assert start_minimized_from_settings({"schedule": {"start_minimized": False}}) is False
    assert start_minimized_from_settings({"schedule": {}}) is True
    assert minimized_start_requested(["--start-minimized"]) is True
    assert minimized_start_requested([]) is False


def test_minimized_argument_is_optional_for_existing_registration_command() -> None:
    store = MemoryStore()
    controller = AutostartController(store=store)
    controller.set_enabled(True)
    assert VALUE_NAME in store.values
    assert "--start-minimized" in store.values[VALUE_NAME]

    controller.set_enabled(True, minimized=False)
    assert "--start-minimized" not in store.values[VALUE_NAME]
    assert controller.is_enabled() is True

    controller.set_enabled(False, minimized=False)
    assert VALUE_NAME not in store.values
    assert controller.is_enabled() is False


def test_launch_ui_has_independent_checkboxes_and_no_exe_path(qapp) -> None:
    defaults = {"version": 3, "schedule": DefaultSchedule.default().to_dict()}
    client = FakeSettingsClient(defaults)
    store = MemoryStore()
    controller = AutostartController(store=store)
    dialog = SettingsDialog(client, InlineExecutor(), autostart=controller)
    try:
        assert any(box.title() == "Запуск" for box in dialog.findChildren(QGroupBox))
        assert all(box.title() != "Автозапуск" for box in dialog.findChildren(QGroupBox))
        assert dialog.start_minimized_check.text() == "Запускать свёрнутым"
        assert dialog.autostart_check.text() == "Запускать при входе в систему"
        assert "при входе в систему" not in dialog.start_minimized_check.text()
        assert all(".exe" not in label.text() for label in dialog.findChildren(QLabel))

        dialog.start_minimized_check.setChecked(False)
        dialog.autostart_check.setChecked(True)
        dialog.save()
        assert controller.is_enabled() is True
        assert "--start-minimized" not in store.values[VALUE_NAME]
        assert dialog.collect_schedule()["start_minimized"] is False
        saved = client.calls[0][0]
        assert saved["start_minimized"] is False
        assert client.calls[0][1] == 3
        assert dialog.result() == dialog.DialogCode.Accepted
    finally:
        dialog.poll_timer.stop() if hasattr(dialog, "poll_timer") else None
        dialog.deleteLater()
        qapp.processEvents()


def test_disabling_registration_does_not_force_minimized_setting(qapp) -> None:
    client = FakeSettingsClient({"version": 3, "schedule": DefaultSchedule.default().to_dict()})
    store = MemoryStore()
    controller = AutostartController(store=store)
    dialog = SettingsDialog(client, InlineExecutor(), autostart=controller)
    try:
        dialog.start_minimized_check.setChecked(False)
        dialog.autostart_check.setChecked(False)
        dialog.save()
        assert VALUE_NAME not in store.values
        assert dialog.collect_schedule()["start_minimized"] is False
    finally:
        dialog.deleteLater()
        qapp.processEvents()
