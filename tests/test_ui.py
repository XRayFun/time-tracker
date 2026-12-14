"""Smoke-тесты главного окна на Qt (offscreen): fake client без сети и блокировок."""

from __future__ import annotations

import os
from datetime import datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtWidgets import QApplication

from time_tracker.ui.api_client import ApiClientError
from time_tracker.ui.main_window import (
    BTN_START,
    BTN_STOP,
    InlineExecutor,
    MainWindow,
    fmt_hm,
    fmt_hms,
)

pytestmark = pytest.mark.filterwarnings("ignore")


class FakeClient:
    """Подменяет ApiClient: без сети, canned-ответы, счётчик вызовов."""

    def __init__(self) -> None:
        self.healthy = True
        self.active_start = None
        self.state_calls = 0
        self.calls: list[str] = []
        self.intervals: list[dict] = []
        self.state_extra: dict = {}
        self.report_result: dict = {"markdown": "# Отчёт о рабочем времени", "file_path": "reports/work-time-2026-12.md"}
        self.fail_next = False

    # -------------------------------------------------------------- данные

    def set_active(self, iso: str) -> None:
        self.active_start = iso

    def _check(self) -> None:
        if self.fail_next:
            self.fail_next = False
            raise ApiClientError("Backend недоступен", code="BACKEND_UNAVAILABLE")

    def state(self) -> dict:
        self.state_calls += 1
        self.calls.append("state")
        self._check()
        active = (
            {"id": 1, "start_at": self.active_start, "active": True, "version": 1, "deleted_at": None}
            if self.active_start
            else None
        )
        return {
            "active_interval": active,
            "today": {
                "worked_seconds": 17700,   # 4 ч 55 мин
                "norm_seconds": 28800,     # 8 ч
                "overtime_seconds": 0,
                "shortfall_seconds": 11100,
            },
            **self.state_extra,
        }

    def list_intervals(self, **kwargs) -> dict:
        self.calls.append(f"list:{kwargs.get('month')}")
        self._check()
        return {"items": list(self.intervals), "total": len(self.intervals)}

    def toggle(self) -> dict:
        self.calls.append("toggle")
        self._check()
        self.active_start = None if self.active_start else "2026-12-03T13:15:00+03:00"
        return {}

    def start(self) -> dict:
        self.calls.append("start")
        self.active_start = "2026-12-03T13:15:00+03:00"
        return {}

    def stop(self) -> dict:
        self.calls.append("stop")
        self.active_start = None
        return {}

    def create_interval(self, start_at: str, end_at: str, *, comment: str | None = None) -> dict:
        self.calls.append("create")
        self._check()
        item = {
            "id": 10 + len(self.intervals),
            "start_at": start_at,
            "end_at": end_at,
            "duration_seconds": 3600,
            "active": False,
            "version": 1,
            "deleted_at": None,
            "comment": comment,
        }
        self.intervals.insert(0, item)
        return item

    def update_interval(self, interval_id: int, version: int, **fields) -> dict:
        self.calls.append(f"update:{interval_id}:{version}")
        self._check()
        for item in self.intervals:
            if item["id"] == interval_id:
                item.update(fields)
                item["version"] = version + 1
                return item
        raise ApiClientError("Запись не найдена", code="NOT_FOUND", status=404)

    def delete_interval(self, interval_id: int) -> None:
        self.calls.append(f"delete:{interval_id}")
        for item in self.intervals:
            if item["id"] == interval_id:
                item["deleted_at"] = "2026-12-03T20:00:00+03:00"

    def restore_interval(self, interval_id: int) -> dict:
        self.calls.append(f"restore:{interval_id}")
        for item in self.intervals:
            if item["id"] == interval_id:
                item["deleted_at"] = None
                item["version"] += 1
                return item
        raise ApiClientError("Запись не найдена", code="NOT_FOUND", status=404)

    def calendar_days(self, month: str) -> list:
        self.calls.append(f"calendar_days:{month}")
        return []

    def calendar_day(self, date: str) -> dict:
        return {"date": date, "kind": "WORKDAY", "norm_minutes": 480, "source": "TEMPLATE"}

    def put_calendar_day(self, *args, **kwargs) -> dict:
        return {}

    def delete_calendar_day(self, date: str) -> None:
        pass

    def monthly_report(self, month: str, **kwargs) -> dict:
        self.calls.append(f"report:{month}")
        self._check()
        return self.report_result


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    import gc

    gc.collect()
    app.processEvents()


@pytest.fixture()
def window(qapp):
    client = FakeClient()
    clock = lambda: datetime(2026, 12, 3, 14, 39, 18)  # noqa: E731
    win = MainWindow(
        client,  # type: ignore[arg-type]
        executor=InlineExecutor(),
        clock=clock,
        poll_interval_ms=10 ** 9,  # без самопроизвольных срабатываний таймера
    )
    yield win, client
    win.close()


def test_initial_state_idle(window):
    win, client = window
    assert client.state_calls >= 1
    assert win.toggle_button.text() == BTN_START
    assert win.toggle_button.isEnabled()
    assert "Работа не идёт" in win.status_label.text()
    assert "Сегодня отработано: 4 ч 55 мин" in win.today_label.text()
    assert "норма 8 ч 00 мин" in win.today_label.text()
    assert "недоработка 3 ч 05 мин" in win.today_label.text()


def test_backend_unavailable_disables_button_and_status(window):
    win, client = window
    client.fail_next = True
    win.refresh()
    assert not win.toggle_button.isEnabled()
    assert "Backend недоступен" in win.status_label.text()
    assert "Сегодня: данные недоступны" in win.today_label.text()


def test_active_interval_button_and_elapsed(window):
    win, client = window
    client.set_active("2026-12-03T13:15:00+03:00")
    win.refresh()
    assert win.toggle_button.text() == BTN_STOP
    assert "Работа идёт с 13:15" in win.status_label.text()
    # 14:39:18 - 13:15:00 = 1:24:18 — локальный таймер между опросами
    win._tick_elapsed()
    assert "01:24:18" in win.elapsed_label.text()


def test_toggle_mutation_refreshes(window):
    win, client = window
    before = client.state_calls
    win._on_toggle()
    assert "toggle" in client.calls
    assert client.state_calls > before


def test_month_combo_is_current_month(window):
    win, _ = window
    assert win.month_key() == "2026-12"
    assert "Декабрь 2026" in win.month_combo.currentText()


def test_journal_rows_newest_first_and_active(window):
    win, client = window
    client.intervals = [
        {
            "id": 2,
            "start_at": "2026-12-03T13:15:00+03:00",
            "end_at": None,
            "duration_seconds": None,
            "active": True,
            "version": 1,
            "deleted_at": None,
            "comment": "Текущая задача",
        },
        {
            "id": 1,
            "start_at": "2026-12-03T09:00:00+03:00",
            "end_at": "2026-12-03T12:00:00+03:00",
            "duration_seconds": 10800,
            "active": False,
            "version": 1,
            "deleted_at": None,
        },
    ]
    win.refresh()
    assert win.journal.item(0, 0).text() == "03.12.2026"
    assert win.journal.item(0, 3).text() == "активен"
    assert win.journal.item(1, 1).text() == "09:00"
    assert win.journal.item(1, 2).text() == "12:00"
    assert win.journal.item(1, 3).text() == "3 ч 00 мин"
    assert win.journal.item(0, 4).text() == "Текущая задача"
    assert win.journal.item(1, 4).text() == ""


def test_journal_overnight_interval_full_dates(window):
    win, client = window
    client.intervals = [
        {
            "id": 3,
            "start_at": "2026-12-03T23:00:00+03:00",
            "end_at": "2026-12-04T02:00:00+03:00",
            "duration_seconds": 10800,
            "active": False,
            "version": 1,
            "deleted_at": None,
        }
    ]
    win.refresh()
    assert win.journal.item(0, 0).text() == "03.12.2026 — 04.12.2026"
    assert win.journal.item(0, 1).text() == "03.12.2026 23:00"
    assert win.journal.item(0, 2).text() == "04.12.2026 02:00"


def test_deleted_row_enables_restore(window):
    win, client = window
    client.intervals = [
        {
            "id": 5,
            "start_at": "2026-12-02T09:00:00+03:00",
            "end_at": "2026-12-02T10:00:00+03:00",
            "duration_seconds": 3600,
            "active": False,
            "version": 2,
            "deleted_at": "2026-12-02T20:00:00+03:00",
        }
    ]
    win.refresh()
    assert win.journal.item(0, 3).text() == "удалена"
    win.journal.selectRow(0)
    assert not win.edit_button.isEnabled()
    assert not win.delete_button.isEnabled()
    assert win.restore_button.isEnabled()


def test_report_uses_selected_month_and_shows_path(window, monkeypatch):
    win, client = window
    monkeypatch.setattr(
        "time_tracker.ui.main_window.QDialog.exec", lambda self: 0
    )
    win._make_report()
    assert "report:2026-12" in client.calls
    # перед отчётом данные обновляются (10.5)
    assert client.calls.index("state") < client.calls.index("report:2026-12")


def test_mutation_error_keeps_ui_alive(window, monkeypatch):
    win, client = window
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: None))
    client.fail_next = True
    win._on_toggle()
    assert not win.toggle_button.text() or win.toggle_button.text() in (BTN_START, BTN_STOP)


def test_refresh_after_calendar_dialog(window, monkeypatch):
    win, client = window

    class FakeDialog:
        def __init__(self, *a, **k) -> None:
            pass

        def exec(self) -> int:
            return 0

    monkeypatch.setattr(
        "time_tracker.ui.main_window.CalendarDialog", FakeDialog
    )
    before = client.state_calls
    win._open_calendar()
    assert client.state_calls > before


def test_edit_passes_version_to_patch(window, monkeypatch):
    win, client = window
    client.intervals = [
        {
            "id": 9,
            "start_at": "2026-12-03T09:00:00+03:00",
            "end_at": "2026-12-03T12:00:00+03:00",
            "duration_seconds": 10800,
            "active": False,
            "version": 4,
            "deleted_at": None,
            "comment": "Прежний комментарий",
        }
    ]
    win.refresh()
    win.journal.selectRow(0)

    from time_tracker.ui import main_window as mw

    class FakeIntervalDialog:
        def __init__(self, parent, **kwargs) -> None:
            assert kwargs["version"] == 4
            assert kwargs["interval_id"] == 9
            assert kwargs["comment"] == "Прежний комментарий"
            self.version = kwargs["version"]
            self.interval_id = kwargs["interval_id"]

        def exec(self) -> int:
            return mw.QDialog.Accepted

        def start_iso(self) -> str:
            return "2026-12-03T09:30:00+03:00"

        def end_iso(self) -> str:
            return "2026-12-03T12:30:00+03:00"

        def comment_value(self) -> str:
            return "Обновлённый комментарий"

    monkeypatch.setattr(mw, "IntervalDialog", FakeIntervalDialog)
    win._edit_interval()
    assert "update:9:4" in client.calls
    item = client.intervals[0]
    assert item["start_at"] == "2026-12-03T09:30:00+03:00"
    assert item["version"] == 5
    assert item["comment"] == "Обновлённый комментарий"


def test_add_passes_optional_comment(window, monkeypatch):
    win, client = window

    from time_tracker.ui import main_window as mw

    class FakeIntervalDialog:
        def exec(self) -> int:
            return mw.QDialog.Accepted

        def start_iso(self) -> str:
            return "2026-12-03T09:00:00+03:00"

        def end_iso(self) -> str:
            return "2026-12-03T12:00:00+03:00"

        def comment_value(self) -> str:
            return "Новая задача"

    monkeypatch.setattr(mw, "IntervalDialog", lambda *args, **kwargs: FakeIntervalDialog())
    win._open_add_dialog({"schedule": {}})
    assert client.intervals[0]["comment"] == "Новая задача"


def test_interval_dialog_comment_optional_and_normalized(qapp):
    from time_tracker.ui.interval_dialog import IntervalDialog

    dialog = IntervalDialog(
        start_at=datetime(2026, 12, 3, 9, 0, 0),
        end_at=datetime(2026, 12, 3, 12, 0, 0),
        comment="Исходный комментарий",
    )
    try:
        assert dialog.comment.isVisibleTo(dialog)
        assert dialog.comment.maxLength() == 500
        assert dialog.comment_value() == "Исходный комментарий"
        dialog.comment.setText("  Уточнение  ")
        assert dialog.comment_value() == "Уточнение"
        dialog.comment.clear()
        assert dialog.comment_value() is None
        dialog.comment.setText("   ")
        assert dialog.comment_value() is None
    finally:
        dialog.close()


def test_default_clock_is_moscow_wall_time():
    """Часы по умолчанию — московское время, зона Windows не влияет."""
    from datetime import datetime as dt

    from time_tracker.domain.time import MOSCOW_TZ
    from time_tracker.ui.main_window import MainWindow as MW

    client = FakeClient()
    win = MW(client, executor=InlineExecutor(), poll_interval_ms=10**9)
    try:
        value = win.clock()
        assert value.tzinfo is None  # наивное московское время
        expected = dt.now(MOSCOW_TZ).replace(tzinfo=None, microsecond=0)
        assert abs((expected - value).total_seconds()) < 5
        assert value.microsecond == 0
    finally:
        win.close()


def test_frozen_backend_command_prefers_sibling_exe(monkeypatch, tmp_path):
    """dist/ui/ui.exe → backend берётся из ../backend/backend.exe одним exe."""
    import sys

    from time_tracker.ui import backend_process as bp

    ui_dir = tmp_path / "ui"
    backend_dir = tmp_path / "backend"
    ui_dir.mkdir()
    backend_dir.mkdir()
    ui_exe = ui_dir / "ui.exe"
    ui_exe.write_bytes(b"")
    backend_exe = backend_dir / "backend.exe"
    backend_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(ui_exe))
    assert bp.default_backend_command() == [str(backend_exe)]


def test_frozen_backend_command_fallback_without_sibling(monkeypatch, tmp_path):
    """Без sibling ../backend/backend.exe — fallback на текущий exe с флагом."""
    import sys

    from time_tracker.ui import backend_process as bp

    ui_dir = tmp_path / "ui"
    ui_dir.mkdir()
    ui_exe = ui_dir / "ui.exe"
    ui_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(ui_exe))
    assert bp.default_backend_command() == [str(ui_exe), "--time-tracker-api"]


def test_source_backend_command_unchanged(monkeypatch):
    """В source-режиме команда не менялась: python -m time_tracker.api."""
    import sys

    from time_tracker.ui import backend_process as bp

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert bp.default_backend_command() == [sys.executable, "-m", "time_tracker.api"]


def test_format_helpers():
    assert fmt_hm(0) == "0 ч 00 мин"
    assert fmt_hm(10800) == "3 ч 00 мин"
    assert fmt_hm(17700) == "4 ч 55 мин"
    assert fmt_hms(0) == "00:00:00"
    assert fmt_hms(5058) == "01:24:18"


def test_report_dialog_shows_markdown_and_path(window, monkeypatch):
    win, client = window
    captured: dict = {}

    class FakeDialog:
        def __init__(self, parent=None) -> None:
            captured["parent"] = parent

        def setWindowTitle(self, title: str) -> None:
            captured["title"] = title

        def resize(self, w: int, h: int) -> None:
            pass

        def exec(self) -> int:
            return 0

        def reject(self) -> None:
            pass

        def accept(self) -> None:
            pass

    monkeypatch.setattr("time_tracker.ui.main_window.QDialog", FakeDialog)
    monkeypatch.setattr(
        "time_tracker.ui.main_window.QVBoxLayout",
        lambda *a, **k: type("L", (), {"addWidget": lambda self, w: None})(),
    )
    class FakeButton:
        def setText(self, text: str) -> None:
            captured["close_text"] = text

    class FakeSignal:
        def connect(self, cb) -> None:
            pass

    class FakeButtonBox:
        Close = 2097152

        def __init__(self, *a, **k) -> None:
            self.rejected = FakeSignal()
            self.clicked = FakeSignal()

        def button(self, std):
            return FakeButton()

    monkeypatch.setattr("time_tracker.ui.main_window.QDialogButtonBox", FakeButtonBox)

    class FakeLabel:
        def __init__(self, text: str) -> None:
            captured["path"] = text

        def setWordWrap(self, flag: bool) -> None:
            pass

    class FakeText:
        def __init__(self) -> None:
            pass

        def setPlainText(self, value: str) -> None:
            captured["markdown"] = value

        def setReadOnly(self, flag: bool) -> None:
            pass

    monkeypatch.setattr("time_tracker.ui.main_window.QLabel", FakeLabel)
    monkeypatch.setattr("time_tracker.ui.main_window.QPlainTextEdit", FakeText)
    win._show_report(client.report_result)
    assert "reports/work-time-2026-12.md" in captured["path"]
    assert captured["markdown"].startswith("# Отчёт")


@pytest.mark.parametrize("fail", [False, True], ids=["done", "failed"])
def test_async_executor_keeps_signals_alive_until_gui_delivery(qapp, monkeypatch, fail):
    """QRunnable может завершиться раньше доставки результата в GUI-поток."""
    import gc

    from PySide6.QtCore import QEventLoop, QThreadPool, QTimer

    from time_tracker.ui import main_window as mw
    from time_tracker.ui.main_window import AsyncExecutor

    class ForcedWorkerGc(mw._Worker):
        def run(self) -> None:
            super().run()
            self.signals = None
            gc.collect()

    monkeypatch.setattr(mw, "_Worker", ForcedWorkerGc)
    pool = QThreadPool()
    pool.setMaxThreadCount(1)
    executor = AsyncExecutor(pool=pool)
    results: list[object] = []
    errors: list[Exception] = []
    loop = QEventLoop()
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.setInterval(2000)
    timeout.timeout.connect(loop.quit)

    def on_done(result: object) -> None:
        results.append(result)
        loop.quit()

    def on_error(error: Exception) -> None:
        errors.append(error)
        loop.quit()

    def operation() -> object:
        if fail:
            raise ValueError("test error")
        return 42

    executor.submit(operation, on_done, on_error)
    timeout.start()
    loop.exec()
    timeout.stop()
    pool.waitForDone(2000)
    qapp.processEvents()

    assert results == ([] if fail else [42])
    assert len(errors) == int(fail)
    if fail:
        assert str(errors[0]) == "test error"
    assert not [child for child in executor.children() if isinstance(child, mw._WorkerSignals)]
