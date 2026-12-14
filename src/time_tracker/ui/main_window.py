"""Главное окно учёта рабочего времени (PySide6).

Вся работа с данными — через REST API в фоновых потоках; UI не блокируется.
Локальный таймер активного интервала — только отображение между опросами,
источником учёта остаётся backend.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, Signal, QRunnable, QThreadPool
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QComboBox,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .api_client import ApiClient, ApiClientError
from .autostart import AutostartController
from .calendar_dialog import CalendarDialog, format_minutes, month_label
from .i18n import format_date, language_manager, tr
from .interval_dialog import IntervalDialog
from .icons import load_app_icon
from .settings_dialog import SettingsDialog
from .tray import TrayController
from ..domain.time import MOSCOW_TZ

MOSCOW_TZ_OFFSET = timedelta(hours=3)
POLL_INTERVAL_MS = 5000
TICK_INTERVAL_MS = 1000
MONTH_CHOICES = 12

BTN_START = "Начать работу"
BTN_STOP = "Завершить работу"


def fmt_hm(seconds: float) -> str:
    """Локализованная длительность с округлением до целых минут."""
    return format_minutes((int(seconds) + 30) // 60)


def fmt_hms(seconds: float) -> str:
    total = max(int(seconds), 0)
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def parse_server_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


# ------------------------------------------------------------------ executor


class _WorkerSignals(QObject):
    done = Signal(object)
    failed = Signal(object)


class _Worker(QRunnable):
    def __init__(self, fn: Callable[[], Any], signals: _WorkerSignals) -> None:
        super().__init__()
        self.fn = fn
        self.signals = signals

    def run(self) -> None:  # pragma: no cover - выполняется в потоке пула
        try:
            result = self.fn()
        except Exception as exc:  # noqa: BLE001
            self.signals.failed.emit(exc)
        else:
            self.signals.done.emit(result)


class AsyncExecutor(QObject):
    """QThreadPool-исполнитель с сигналами результата; в тестах подменяется."""

    def __init__(self, pool: QThreadPool | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pool = pool or QThreadPool.globalInstance()

    def submit(
        self,
        fn: Callable[[], Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        # QRunnable живёт до завершения worker'а, а callback доставляется позже.
        # Владение parent'ом в GUI-потоке исключает удаление sender'а до доставки.
        signals = _WorkerSignals(self)

        def deliver(callback: Callable[[Any], None], value: Any) -> None:
            try:
                callback(value)
            finally:
                # Очистка после обработки, уже в owning GUI-потоке, без накопления.
                signals.deleteLater()

        signals.done.connect(lambda result: deliver(on_done, result))
        signals.failed.connect(lambda error: deliver(on_error, error))
        self.pool.start(_Worker(fn, signals))


class InlineExecutor(AsyncExecutor):
    """Синхронный исполнитель для тестов: без сети и без реальных потоков."""

    def submit(
        self,
        fn: Callable[[], Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001
            on_error(exc)
        else:
            on_done(result)


# ------------------------------------------------------------------- window


class MainWindow(QMainWindow):
    """Одно окно: главная кнопка, итоги дня, журнал месяца, календарь, отчёт."""

    def __init__(
        self,
        client: ApiClient | None = None,
        *,
        executor: AsyncExecutor | None = None,
        clock: Callable[[], datetime] | None = None,
        poll_interval_ms: int = POLL_INTERVAL_MS,
        parent: QWidget | None = None,
        start_minimized: bool = True,
    ) -> None:
        super().__init__(parent)
        self.client = client or ApiClient()
        self.executor = executor or AsyncExecutor(parent=self)
        self.clock = clock or (
            lambda: datetime.now(MOSCOW_TZ).replace(tzinfo=None, microsecond=0)
        )
        self._active_start: datetime | None = None
        self._state: dict[str, Any] = {}
        self._intervals: list[dict[str, Any]] = []
        self._refresh_in_flight = False
        self._toggle_in_flight = False
        self._selected_interval_id: int | None = None
        self._exiting = False
        self._settings_in_flight = False
        self._defaults_in_flight = False
        self._backend_error = ""
        try:
            self._autostart: AutostartController | None = AutostartController(
                start_minimized=start_minimized
            )
        except RuntimeError:
            self._autostart = None

        self.setWindowTitle(tr("Учёт рабочего времени"))
        self.setWindowIcon(load_app_icon())
        self.setMinimumSize(720, 560)
        self._build_ui()
        self._populate_months()
        self._tray = TrayController(
            self,
            on_toggle=self._on_toggle,
            on_exit=self.request_exit,
            on_settings=self._open_settings,
        )
        self._tray.show()
        language_manager().language_changed.connect(self._retranslate_ui)

        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(poll_interval_ms)
        self.poll_timer.timeout.connect(self.refresh)
        self.poll_timer.start()

        self.tick_timer = QTimer(self)
        self.tick_timer.setInterval(TICK_INTERVAL_MS)
        self.tick_timer.timeout.connect(self._tick_elapsed)
        self.tick_timer.start()

        self.refresh()

    def minimize_to_tray(self) -> None:
        """Старт из автозапуска: без главного окна, работа продолжается через tray."""
        if self._tray.available():
            self.hide()
        else:
            # Headless/ограниченное окружение не должно оставить приложение невидимым.
            self.showMinimized()

    def request_exit(self) -> None:
        self._exiting = True
        self._tray.hide()
        self.close()
        application = QApplication.instance()
        if application is not None:
            application.quit()

    # ----------------------------------------------------------------- UI

    def _build_ui(self) -> None:
        central = QWidget(self)
        layout = QVBoxLayout(central)

        self.status_label = QLabel(tr("Статус: подключение к backend…"))
        self.elapsed_label = QLabel(tr("Текущий интервал: —"))
        self.today_label = QLabel(tr("Сегодня: —"))
        for label in (self.status_label, self.elapsed_label, self.today_label):
            layout.addWidget(label)

        self.toggle_button = QPushButton(tr(BTN_START))
        self.toggle_button.clicked.connect(self._on_toggle)
        layout.addWidget(self.toggle_button)

        month_row = QHBoxLayout()
        self.month_label = QLabel(tr("Месяц:"))
        month_row.addWidget(self.month_label)
        self.month_combo = QComboBox()
        self.month_combo.currentIndexChanged.connect(self._on_month_changed)
        month_row.addWidget(self.month_combo, stretch=1)
        self.calendar_button = QPushButton(tr("Настройка календаря"))
        self.calendar_button.clicked.connect(self._open_calendar)
        month_row.addWidget(self.calendar_button)
        layout.addLayout(month_row)

        self.journal = QTableWidget(0, 5, self)
        self.journal.setHorizontalHeaderLabels(
            [tr("Дата"), tr("Начало"), tr("Окончание"), tr("Длительность"), tr("Комментарий")]
        )
        self.journal.horizontalHeader().setStretchLastSection(True)
        self.journal.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.journal.setSelectionMode(QAbstractItemView.SingleSelection)
        self.journal.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.journal.itemSelectionChanged.connect(self._on_row_selected)
        layout.addWidget(self.journal, stretch=1)

        buttons = QHBoxLayout()
        self.add_button = QPushButton(tr("Добавить"))
        self.add_button.clicked.connect(self._add_interval)
        self.edit_button = QPushButton(tr("Изменить"))
        self.edit_button.clicked.connect(self._edit_interval)
        self.delete_button = QPushButton(tr("Удалить"))
        self.delete_button.clicked.connect(self._delete_interval)
        self.restore_button = QPushButton(tr("Восстановить"))
        self.restore_button.clicked.connect(self._restore_interval)
        self.report_button = QPushButton(tr("Сформировать отчёт"))
        self.report_button.clicked.connect(self._make_report)
        self.settings_button = QPushButton(tr("Настройки…"))
        self.settings_button.clicked.connect(self._open_settings)
        for btn in (
            self.add_button, self.edit_button, self.delete_button,
            self.restore_button, self.report_button, self.settings_button,
        ):
            buttons.addWidget(btn)
        layout.addLayout(buttons)
        self.setCentralWidget(central)

    def _populate_months(self) -> None:
        now = self.clock()
        selected = self.month_combo.currentData()
        self.month_combo.blockSignals(True)
        self.month_combo.clear()
        for offset in range(MONTH_CHOICES):
            month = now.month - offset
            year = now.year
            while month <= 0:
                month += 12
                year -= 1
            key = f"{year:04d}-{month:02d}"
            self.month_combo.addItem(month_label(year, month), key)
        index = max(0, self.month_combo.findData(selected))
        self.month_combo.setCurrentIndex(index)
        self.month_combo.blockSignals(False)

    def _retranslate_ui(self, _code: str = "") -> None:
        self.setWindowTitle(tr("Учёт рабочего времени"))
        self.month_label.setText(tr("Месяц:"))
        self.calendar_button.setText(tr("Настройка календаря"))
        self.add_button.setText(tr("Добавить"))
        self.edit_button.setText(tr("Изменить"))
        self.delete_button.setText(tr("Удалить"))
        self.restore_button.setText(tr("Восстановить"))
        self.report_button.setText(tr("Сформировать отчёт"))
        self.settings_button.setText(tr("Настройки…"))
        self.journal.setHorizontalHeaderLabels(
            [tr("Дата"), tr("Начало"), tr("Окончание"), tr("Длительность"), tr("Комментарий")]
        )
        self._populate_months()
        if self._state:
            self._render_state()
            self._render_journal()
        elif self._backend_error:
            self._set_backend_down(self._backend_error)
        else:
            self.status_label.setText(tr("Статус: подключение к backend…"))
            self.elapsed_label.setText(tr("Текущий интервал: —"))
            self.today_label.setText(tr("Сегодня: —"))

    def month_key(self) -> str:
        return str(self.month_combo.currentData() or "")

    def _on_month_changed(self, _index: int) -> None:
        self.refresh()

    def selected_row(self) -> dict[str, Any] | None:
        row = self.journal.currentRow()
        if 0 <= row < len(self._intervals):
            return self._intervals[row]
        return None

    # ------------------------------------------------------------ refresh

    def refresh(self) -> None:
        """Опрос состояния и журнала выбранного месяца (в фоне)."""
        if self._refresh_in_flight:
            return
        self._refresh_in_flight = True
        month = self.month_key()
        client = self.client

        def fetch() -> tuple[dict[str, Any], dict[str, Any]]:
            state = client.state()
            intervals = client.list_intervals(
                month=month or None, include_deleted=True, limit=500
            )
            return state, intervals

        self.executor.submit(fetch, self._apply_refresh, self._on_refresh_error)

    def _apply_refresh(self, result: Any) -> None:
        self._refresh_in_flight = False
        state, intervals = result
        self._state = state if isinstance(state, dict) else {}
        items = intervals.get("items") if isinstance(intervals, dict) else None
        self._intervals = list(items) if isinstance(items, list) else []
        self._render_state()
        self._render_journal()

    def _on_refresh_error(self, exc: Exception) -> None:
        self._refresh_in_flight = False
        self._set_backend_down(str(getattr(exc, "message", exc)))

    def _set_backend_down(self, message: str) -> None:
        self._backend_error = message
        self.toggle_button.setEnabled(False)
        self.toggle_button.setText(tr(BTN_START))
        self.status_label.setText(
            tr("Статус: Backend недоступен ({message}); повторная попытка…", message=message)
        )
        self.elapsed_label.setText(tr("Текущий интервал: —"))
        self.today_label.setText(tr("Сегодня: данные недоступны"))
        self._active_start = None
        self._set_actions_enabled(False)
        self._tray.set_state(active=False, backend_available=False, enabled=False)

    def _set_actions_enabled(self, enabled: bool) -> None:
        for btn in (
            self.add_button, self.edit_button, self.delete_button,
            self.restore_button, self.report_button, self.calendar_button,
            self.settings_button,
        ):
            btn.setEnabled(enabled)

    # -------------------------------------------------------------- state

    def _render_state(self) -> None:
        self._set_actions_enabled(True)
        active = self._state.get("active_interval") or {}
        start = parse_server_dt(active.get("start_at"))
        self._active_start = start
        if start:
            self.toggle_button.setEnabled(not self._toggle_in_flight)
            self.toggle_button.setText(tr(BTN_STOP))
            self.status_label.setText(
                tr("Статус: Работа идёт с {time}", time=start.strftime("%H:%M"))
            )
            self._tick_elapsed()
        else:
            self.toggle_button.setEnabled(not self._toggle_in_flight)
            self.toggle_button.setText(tr(BTN_START))
            self.status_label.setText(tr("Статус: Работа не идёт"))
            self.elapsed_label.setText(tr("Текущий интервал: —"))

        today = self._state.get("today") or {}
        worked = today.get("worked_seconds", today.get("worked", 0)) or 0
        norm = today.get("norm_seconds", today.get("norm", 0)) or 0
        overtime = today.get("overtime_seconds", today.get("overtime", 0)) or 0
        shortfall = today.get("shortfall_seconds", today.get("shortfall", 0)) or 0
        self.today_label.setText(
            tr(
                "Сегодня отработано: {worked}; норма {norm}; переработка {overtime}; недоработка {shortfall}",
                worked=fmt_hm(worked), norm=fmt_hm(norm),
                overtime=fmt_hm(overtime), shortfall=fmt_hm(shortfall),
            )
        )
        self._tray.set_state(
            active=bool(active),
            backend_available=True,
            enabled=not self._toggle_in_flight,
        )

    def _tick_elapsed(self) -> None:
        """Локальный отображаемый таймер ЧЧ:ММ:СС между опросами server data."""
        if not self._active_start:
            return
        elapsed = (self.clock() - self._active_start).total_seconds()
        self.elapsed_label.setText(tr("Текущий интервал: {time}", time=fmt_hms(elapsed)))

    # ------------------------------------------------------------ journal

    def _render_journal(self) -> None:
        self.journal.setRowCount(0)
        for interval in self._intervals:  # сервер: новые сверху
            self._append_journal_row(interval)
        self._on_row_selected()

    def _append_journal_row(self, interval: dict[str, Any]) -> None:
        start = parse_server_dt(interval.get("start_at"))
        end = parse_server_dt(interval.get("end_at"))
        deleted = bool(interval.get("deleted_at"))
        active = bool(interval.get("active"))
        row = self.journal.rowCount()
        self.journal.insertRow(row)

        if start and end and start.date() != end.date():
            date_text = f"{format_date(start)} — {format_date(end)}"
            start_text = f"{format_date(start)} {start.strftime('%H:%M')}"
            end_text = f"{format_date(end)} {end.strftime('%H:%M')}"
        elif start:
            date_text = format_date(start)
            start_text = start.strftime("%H:%M")
            end_text = end.strftime("%H:%M") if end else "—"
        else:
            date_text, start_text, end_text = "—", "—", "—"

        duration = interval.get("duration_seconds")
        if deleted:
            duration_text = tr("удалена")
        elif active:
            duration_text = tr("активен")
        elif duration is not None:
            duration_text = format_minutes(int(duration) // 60)
        else:
            duration_text = "—"

        comment_text = str(interval.get("comment") or "")
        for column, text in enumerate(
            (date_text, start_text, end_text, duration_text, comment_text)
        ):
            self.journal.setItem(row, column, QTableWidgetItem(text))

    def _on_row_selected(self) -> None:
        interval = self.selected_row()
        self._selected_interval_id = int(interval["id"]) if interval and interval.get("id") else None
        deleted = bool(interval and interval.get("deleted_at"))
        active = bool(interval and interval.get("active"))
        self.edit_button.setEnabled(self._selected_interval_id is not None and not deleted)
        self.delete_button.setEnabled(self._selected_interval_id is not None and not deleted and not active)
        self.restore_button.setEnabled(self._selected_interval_id is not None and deleted)

    # ----------------------------------------------------------- mutations

    def _on_toggle(self) -> None:
        if self._toggle_in_flight or not self.toggle_button.isEnabled():
            return
        self._toggle_in_flight = True
        self.toggle_button.setEnabled(False)
        self._tray.set_state(
            active=bool(self._state.get("active_interval")),
            backend_available=True,
            enabled=False,
        )
        self.executor.submit(
            self.client.toggle,
            self._on_toggle_done,
            self._on_toggle_error,
        )

    def _on_toggle_done(self, _result: Any) -> None:
        self._toggle_in_flight = False
        self.refresh()

    def _on_toggle_error(self, exc: Exception) -> None:
        self._toggle_in_flight = False
        self._mutation_error("Переключение учёта")(exc)

    def _add_interval(self) -> None:
        # Дефолтные границы рабочего дня берутся асинхронно из настроек;
        # месяцы/выбранная дата окна не затрагиваются.
        if self._defaults_in_flight:
            return
        self._defaults_in_flight = True
        self.executor.submit(
            self.client.get_default_settings,
            self._open_add_dialog,
            self._defaults_error("Добавление записи"),
        )

    def _defaults_error(self, action: str) -> Callable[[Exception], None]:
        def handler(exc: Exception) -> None:
            self._defaults_in_flight = False
            self._mutation_error(action)(exc)

        return handler

    def _open_add_dialog(self, defaults: Any) -> None:
        self._defaults_in_flight = False
        schedule = defaults.get("schedule") if isinstance(defaults, dict) else None
        schedule = schedule if isinstance(schedule, dict) else {}
        dialog = IntervalDialog(
            self,
            start_at=self.clock(),
            default_work_start=schedule.get("work_start"),
            default_work_end=schedule.get("work_end"),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        start_iso, end_iso = dialog.start_iso(), dialog.end_iso()
        comment = dialog.comment_value()

        def mutate() -> Any:
            return self.client.create_interval(start_iso, end_iso, comment=comment)

        self.executor.submit(mutate, lambda _r: self.refresh(), self._mutation_error("Добавление записи"))

    def _edit_interval(self) -> None:
        interval = self.selected_row()
        if not interval or interval.get("deleted_at"):
            return
        start = parse_server_dt(interval.get("start_at"))
        end = parse_server_dt(interval.get("end_at"))
        dialog = IntervalDialog(
            self,
            start_at=start,
            end_at=end,
            version=int(interval.get("version") or 1),
            interval_id=int(interval.get("id") or 0),
            comment=interval.get("comment"),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        interval_id = dialog.interval_id
        version = int(dialog.version or 0)
        start_iso, end_iso = dialog.start_iso(), dialog.end_iso()
        comment = dialog.comment_value()

        def mutate() -> Any:
            return self.client.update_interval(
                interval_id,
                version,
                start_at=start_iso,
                end_at=end_iso,
                comment=comment,
            )

        self.executor.submit(mutate, lambda _r: self.refresh(), self._mutation_error("Изменение записи"))

    def _delete_interval(self) -> None:
        interval = self.selected_row()
        if not interval or interval.get("deleted_at") or interval.get("active"):
            return
        confirm = QMessageBox.question(
            self,
            tr("Удаление записи"),
            tr("Удалить выбранную запись? Запись можно будет восстановить."),
            QMessageBox.Yes | QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        interval_id = int(interval["id"])

        def mutate() -> Any:
            return self.client.delete_interval(interval_id)

        self.executor.submit(mutate, lambda _r: self.refresh(), self._mutation_error("Удаление записи"))

    def _restore_interval(self) -> None:
        interval = self.selected_row()
        if not interval:
            return
        interval_id = int(interval["id"])

        def mutate() -> Any:
            return self.client.restore_interval(interval_id)

        self.executor.submit(mutate, lambda _r: self.refresh(), self._mutation_error("Восстановление записи"))

    def _mutation_error(self, action: str) -> Callable[[Exception], None]:
        def handler(exc: Exception) -> None:
            self.refresh()
            message = getattr(exc, "message", None) or str(exc)
            code = getattr(exc, "code", "")
            QMessageBox.critical(
                self, tr(action), f"{message}" + (tr("(код {code})", code=code) if code else "")
            )

        return handler

    # ----------------------------------------------------------- settings

    def _open_settings(self) -> None:
        """Открыть настройки: сначала асинхронно получить defaults."""
        if self._settings_in_flight:
            return
        self._settings_in_flight = True
        self.executor.submit(
            self.client.get_default_settings,
            self._show_settings,
            self._defaults_error("Настройки"),
        )

    def _show_settings(self, defaults: Any) -> None:
        self._settings_in_flight = False
        if not isinstance(defaults, dict):
            defaults = {}
        dialog = SettingsDialog(
            self.client,
            self.executor,
            autostart=self._autostart,
            parent=self,
        )
        dialog.settings_saved.connect(lambda _schedule: self.refresh())
        dialog.exec()

    # ----------------------------------------------------------- calendar

    def _open_calendar(self) -> None:
        now = self.clock()
        key = self.month_key()
        try:
            year, month = (int(part) for part in key.split("-"))
        except ValueError:
            year, month = now.year, now.month
        dialog = CalendarDialog(self.client, year, month, parent=self)
        dialog.exec()
        self.refresh()  # после возвращения из диалога календаря

    # ------------------------------------------------------------- report

    def _make_report(self) -> None:
        month = self.month_key()
        # Перед созданием отчёта данные обновляются (10.5).
        self.refresh()

        def mutate() -> dict[str, Any]:
            return self.client.monthly_report(month, include_active=True, save_to_file=True)

        self.executor.submit(mutate, self._show_report, self._mutation_error("Формирование отчёта"))

    def _show_report(self, result: dict[str, Any]) -> None:
        markdown = str(result.get("markdown") or result.get("content") or "")
        path = result.get("file_path") or result.get("path")
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("Отчёт за месяц"))
        dialog.resize(640, 520)
        layout = QVBoxLayout(dialog)
        path_label = QLabel(
            tr("Файл сохранён: {path}", path=path) if path else tr("Файл не сохранялся")
        )
        path_label.setWordWrap(True)
        layout.addWidget(path_label)
        text = QPlainTextEdit()
        text.setPlainText(markdown)
        text.setReadOnly(True)
        layout.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=dialog)
        buttons.button(QDialogButtonBox.Close).setText(tr("Закрыть"))
        buttons.rejected.connect(dialog.reject)
        buttons.clicked.connect(dialog.accept)
        layout.addWidget(buttons)
        dialog.exec()

    # -------------------------------------------------------------- focus

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self.refresh()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._exiting and self._tray.available():
            event.ignore()
            self.hide()
            return
        self.poll_timer.stop()
        self.tick_timer.stop()
        super().closeEvent(event)
