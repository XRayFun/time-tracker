from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from time_tracker.ui.__main__ import minimized_start_requested
from time_tracker.ui.icons import icon_path, load_app_icon
from time_tracker.ui.main_window import BTN_START, BTN_STOP, InlineExecutor, MainWindow
from time_tracker.ui.tray import TrayController

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone(timedelta(hours=3)))


class FakeTrayClient:
    def __init__(self) -> None:
        self.active = False
        self.toggle_calls = 0

    def state(self):
        return {
            "active": self.active,
            "active_interval": {"id": 1, "start_at": "2026-12-03T09:00:00+03:00"}
            if self.active
            else None,
            "today": {
                "worked_seconds": 0,
                "norm_seconds": 28800,
                "overtime_seconds": 0,
                "shortfall_seconds": 28800,
            },
        }

    def toggle(self, start_at=None, end_at=None):
        self.toggle_calls += 1
        self.active = not self.active
        return {
            "id": 1,
            "start_at": "2026-12-03T09:00:00+03:00",
            "end_at": None if self.active else "2026-12-03T10:00:00+03:00",
            "active": self.active,
        }

    def list_intervals(self, **_kwargs):
        items = [
            {
                "id": 1,
                "start_at": "2026-12-03T09:00:00+03:00",
                "end_at": None if self.active else "2026-12-03T10:00:00+03:00",
                "active": self.active,
                "duration_seconds": 3600,
                "deleted_at": None,
                "version": 1,
            }
        ]
        return {"items": items, "total": 1, "limit": 100, "offset": 0}


class DeferredToggleExecutor(InlineExecutor):
    def __init__(self) -> None:
        self.pending = []

    def submit(self, fn, on_done=None, on_error=None):
        if getattr(fn, "__name__", "") == "toggle":
            self.pending.append((fn, on_done, on_error))
            return None
        return super().submit(fn, on_done, on_error)


@pytest.fixture(scope="session")
def qapp():
    application = QApplication.instance() or QApplication([])
    application.setQuitOnLastWindowClosed(False)
    yield application
    application.processEvents()


@pytest.fixture
def client():
    return FakeTrayClient()


@pytest.fixture
def window(qapp, client):
    instance = MainWindow(
        client,
        executor=InlineExecutor(),
        clock=lambda: NOW.replace(tzinfo=None),
    )
    yield instance
    instance._tray.hide()
    instance.poll_timer.stop()
    instance.tick_timer.stop()
    instance.deleteLater()
    qapp.processEvents()


def test_generated_icon_loads_for_taskbar_and_tray(window) -> None:
    assert icon_path().is_file()
    assert not load_app_icon().isNull()
    assert not window.windowIcon().isNull()
    assert not window._tray.icon.icon().isNull()


def test_source_icon_path_does_not_depend_on_runtime_home(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TIME_TRACKER_HOME", str(tmp_path))
    expected = Path(__file__).resolve().parents[1] / "assets" / "time-tracker.ico"
    assert icon_path() == expected


def test_single_tray_click_toggles_start_and_stop(window, client) -> None:
    assert window.toggle_button.text() == BTN_START
    window._tray._on_activated(QSystemTrayIcon.ActivationReason.Trigger)
    assert client.toggle_calls == 1
    assert window.toggle_button.text() == BTN_STOP
    assert "работа идёт" in window._tray.icon.toolTip()

    window._tray._on_activated(QSystemTrayIcon.ActivationReason.Trigger)
    assert client.toggle_calls == 2
    assert window.toggle_button.text() == BTN_START
    assert "работа не идёт" in window._tray.icon.toolTip()


def test_other_tray_activation_reasons_do_not_toggle(window, client) -> None:
    for reason in (
        QSystemTrayIcon.ActivationReason.DoubleClick,
        QSystemTrayIcon.ActivationReason.MiddleClick,
        QSystemTrayIcon.ActivationReason.Context,
        QSystemTrayIcon.ActivationReason.Unknown,
    ):
        window._tray._on_activated(reason)
    assert client.toggle_calls == 0


def test_tray_click_during_request_does_not_submit_second_toggle(qapp, client) -> None:
    executor = DeferredToggleExecutor()
    window = MainWindow(client, executor=executor, clock=lambda: NOW.replace(tzinfo=None))
    try:
        window._tray._on_activated(QSystemTrayIcon.ActivationReason.Trigger)
        window._tray._on_activated(QSystemTrayIcon.ActivationReason.Trigger)
        assert len(executor.pending) == 1
        assert not window._tray.toggle_action.isEnabled()

        fn, on_done, on_error = executor.pending.pop()
        fn()
        on_done({"active": True})
        assert client.toggle_calls == 1
        assert not window._toggle_in_flight
        assert window._tray.toggle_action.isEnabled()
    finally:
        window._tray.hide()
        window.poll_timer.stop()
        window.tick_timer.stop()
        window.deleteLater()
        qapp.processEvents()


def test_minimized_start_and_window_close_keep_tray_running(monkeypatch, window) -> None:
    monkeypatch.setattr(TrayController, "available", staticmethod(lambda: True))
    window.minimize_to_tray()
    assert not window.isVisible()
    assert window._tray.icon.isVisible()

    window._tray.show_window()
    assert window.isVisible()
    window.close()
    assert not window.isVisible()
    assert window.poll_timer.isActive()
    assert not window._exiting


def test_tray_unavailable_falls_back_to_minimized_window(monkeypatch, window) -> None:
    monkeypatch.setattr(TrayController, "available", staticmethod(lambda: False))
    window.minimize_to_tray()
    assert window.isMinimized()
    assert window.isVisible()


def test_start_minimized_argument_is_explicit() -> None:
    assert minimized_start_requested(["--start-minimized"])
    assert not minimized_start_requested([])
    assert not minimized_start_requested(["other"])


def test_exit_action_closes_gui_and_stops_polling(window) -> None:
    window.request_exit()
    assert window._exiting
    assert not window.poll_timer.isActive()
    assert not window.tick_timer.isActive()
    assert not window._tray.icon.isVisible()
