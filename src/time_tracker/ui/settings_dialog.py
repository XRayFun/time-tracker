"""Диалог настроек: график по умолчанию (REST /settings/defaults) и автозапуск.

Все сетевые вызовы выполняются через переданный executor (не блокируя Qt UI).
Сохранение включает ``version`` (оптимистичная блокировка; конфликт — 422) и
``Idempotency-Key`` (uuid4 на каждую попытку сохранения). Автозапуск применяется
после успешного сохранения графика; его неудача — явное «частичный успех».
"""

from __future__ import annotations

import uuid
from typing import Any

from PySide6.QtCore import Qt, QTime, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from .audit_dialog import AuditDialog
from .autostart import AutostartController
from .calendar_dialog import format_minutes
from .i18n import available_languages, current_language, language_manager, select_language, tr, weekday_names
from .preferences import UiPreferences
from .storage_settings import StorageSettingsWidget

WEEKDAY_RU = [
    "Понедельник", "Вторник", "Среда", "Четверг",
    "Пятница", "Суббота", "Воскресенье",
]
WORKDAY = "WORKDAY"
DAY_OFF = "DAY_OFF"
NORM_MIN = 0
NORM_MAX = 1440


def parse_hms(value: Any) -> QTime | None:
    """'HH:MM:SS' -> QTime; некорректное значение -> None."""
    try:
        parts = str(value).split(":")
        return QTime(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0)
    except (ValueError, IndexError):
        return None


class SettingsDialog(QDialog):
    """Редактор графика по умолчанию + чекбокс автозапуска.

    Сигнал ``settings_saved`` emits после успешного PUT — окно обновляет
    актуальные нормы текущего дня.
    """

    settings_saved = Signal(dict)

    def __init__(
        self,
        client: Any,
        executor: Any,
        *,
        autostart: AutostartController | None = None,
        preferences: UiPreferences | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.executor = executor
        self._autostart = autostart
        self._preferences = preferences or UiPreferences()
        self._version = 0
        self._idempotency_key: str | None = None
        self._save_in_flight = False
        self._load_in_flight = False
        self._error_refresh = None

        self.setWindowTitle(tr("Настройки"))
        self.setMinimumWidth(680)
        self._build_ui()
        language_manager().language_changed.connect(self._retranslate_ui)
        self._set_controls_enabled(False)
        self._load()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self.language_box = QGroupBox(tr("Интерфейс"), self)
        language_layout = QGridLayout(self.language_box)
        self.language_label = QLabel(tr("Язык:"), self.language_box)
        self.language_combo = QComboBox(self.language_box)
        for code, name in available_languages():
            self.language_combo.addItem(name, code)
        self.language_combo.setCurrentIndex(max(0, self.language_combo.findData(current_language())))
        language_layout.addWidget(self.language_label, 0, 0)
        language_layout.addWidget(self.language_combo, 0, 1)
        self.language_hint = QLabel(tr("Выбор языка применяется сразу."), self.language_box)
        self.language_hint.setWordWrap(True)
        language_layout.addWidget(self.language_hint, 1, 0, 1, 2)
        layout.addWidget(self.language_box)
        self.language_combo.currentIndexChanged.connect(self._change_language)

        self.storage_settings = StorageSettingsWidget(self.client, self.executor, parent=self)
        layout.addWidget(self.storage_settings)

        schedule_box = QGroupBox("График по умолчанию", self)
        self.schedule_box = schedule_box
        schedule_layout = QVBoxLayout(schedule_box)

        times = QGridLayout()
        self.work_start = self._time_edit()
        self.work_end = self._time_edit()
        self.lunch_start = self._time_edit()
        self.lunch_end = self._time_edit()
        self.time_labels: list[tuple[str, QLabel]] = []
        for row, (caption, edit) in enumerate(
            (
                ("Начало работы:", self.work_start),
                ("Окончание работы:", self.work_end),
                ("Начало обеда:", self.lunch_start),
                ("Окончание обеда:", self.lunch_end),
            )
        ):
            label = QLabel(caption, schedule_box)
            self.time_labels.append((caption, label))
            times.addWidget(label, row, 0)
            times.addWidget(edit, row, 1)
        schedule_layout.addLayout(times)

        days_grid = QGridLayout()
        self.day_header = QLabel("День", schedule_box)
        self.working_header = QLabel("Работает", schedule_box)
        self.norm_header = QLabel("Норма, мин", schedule_box)
        days_grid.addWidget(self.day_header, 0, 0)
        days_grid.addWidget(self.working_header, 0, 1)
        days_grid.addWidget(self.norm_header, 0, 2)
        self.day_checks: list[QCheckBox] = []
        self.day_norms: list[QSpinBox] = []
        self.weekday_labels: list[QLabel] = []
        for weekday in range(7):
            weekday_label = QLabel(WEEKDAY_RU[weekday], schedule_box)
            self.weekday_labels.append(weekday_label)
            days_grid.addWidget(weekday_label, weekday + 1, 0)
            check = QCheckBox(schedule_box)
            check.stateChanged.connect(self._update_totals)
            norm = QSpinBox(schedule_box)
            norm.setRange(NORM_MIN, NORM_MAX)
            norm.valueChanged.connect(self._update_totals)
            # Чекбокс выключен => норма недоступна и равна 0.
            norm.setEnabled(check.isChecked())
            check.toggled.connect(norm.setEnabled)
            check.toggled.connect(lambda on, n=norm: n.setValue(n.value() if on else 0))
            self.day_checks.append(check)
            self.day_norms.append(norm)
            days_grid.addWidget(check, weekday + 1, 1, alignment=Qt.AlignHCenter)
            days_grid.addWidget(norm, weekday + 1, 2)
        schedule_layout.addLayout(days_grid)

        self.totals_label = QLabel(tr("Норма за неделю: —"), schedule_box)
        schedule_layout.addWidget(self.totals_label)
        layout.addWidget(schedule_box)

        startup_box = QGroupBox("Запуск", self)
        self.startup_box = startup_box
        startup_layout = QVBoxLayout(startup_box)
        self.start_minimized_check = QCheckBox(tr("Запускать свёрнутым"), startup_box)
        self.start_minimized_check.setChecked(True)
        startup_layout.addWidget(self.start_minimized_check)
        if self._autostart is not None:
            self.autostart_check = QCheckBox(
                tr("Запускать при входе в систему"), startup_box
            )
            self.autostart_check.setChecked(self._readback_autostart())
            startup_layout.addWidget(self.autostart_check)
        else:
            self.autostart_check = None
        layout.addWidget(startup_box)

        self.error_label = QLabel("", self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #b00020;")
        layout.addWidget(self.error_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=self)
        buttons.button(QDialogButtonBox.Ok).setText(tr("Сохранить"))
        buttons.button(QDialogButtonBox.Cancel).setText(tr("Отмена"))
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        self._buttons = buttons
        buttons_row = QHBoxLayout()
        self.audit_button = QPushButton(tr("Журнал изменений…"), self)
        self.audit_button.setToolTip(tr("Просмотр аудита и экспорт в CSV"))
        self.audit_button.clicked.connect(self._open_audit)
        buttons_row.addWidget(self.audit_button)
        buttons_row.addStretch(1)
        buttons_row.addWidget(self._buttons)
        layout.addLayout(buttons_row)
        self._retranslate_ui()

    def _retranslate_ui(self, _code: str = "") -> None:
        self.setWindowTitle(tr("Настройки"))
        self.language_box.setTitle(tr("Интерфейс"))
        self.language_label.setText(tr("Язык:"))
        self.language_hint.setText(tr("Выбор языка применяется сразу."))
        self.storage_settings._retranslate_ui()
        self.schedule_box.setTitle(tr("График по умолчанию"))
        for source, label in self.time_labels:
            label.setText(tr(source))
        self.day_header.setText(tr("День"))
        self.working_header.setText(tr("Работает"))
        self.norm_header.setText(tr("Норма, мин"))
        for label, name in zip(self.weekday_labels, weekday_names()):
            label.setText(name)
        self.startup_box.setTitle(tr("Запуск"))
        self.start_minimized_check.setText(tr("Запускать свёрнутым"))
        if self.autostart_check is not None:
            self.autostart_check.setText(tr("Запускать при входе в систему"))
        self.audit_button.setText(tr("Журнал изменений…"))
        self.audit_button.setToolTip(tr("Просмотр аудита и экспорт в CSV"))
        self._buttons.button(QDialogButtonBox.Ok).setText(tr("Сохранить"))
        self._buttons.button(QDialogButtonBox.Cancel).setText(tr("Отмена"))
        self._update_totals()
        if self._error_refresh is not None:
            self._error_refresh()

    def _change_language(self, _index: int) -> None:
        code = self.language_combo.currentData()
        if not code:
            return
        try:
            select_language(str(code), self._preferences)
        except OSError as exc:
            # Язык уже применён, но явно сообщаем, что выбор не сохранился.
            QMessageBox.critical(
                self,
                tr("Сохранение настроек"),
                tr("Не удалось сохранить язык: {message}", message=exc),
            )

    def _open_audit(self) -> None:
        AuditDialog(self.client, self.executor, parent=self).exec()

    @staticmethod
    def _time_edit() -> QTimeEdit:
        edit = QTimeEdit()
        edit.setDisplayFormat("HH:mm:ss")
        return edit

    # ---------------------------------------------------------------- load

    def _load(self) -> None:
        self._load_in_flight = True
        self.executor.submit(
            self.client.get_default_settings, self._apply_loaded, self._on_load_error
        )

    def _apply_loaded(self, data: Any) -> None:
        self._load_in_flight = False
        if not isinstance(data, dict) or not isinstance(data.get("schedule"), dict):
            self._on_load_error(ValueError(tr("Некорректный ответ настроек")))
            return
        schedule = data["schedule"]
        self._version = int(data.get("version") or 0)
        for edit, key in (
            (self.work_start, "work_start"),
            (self.work_end, "work_end"),
            (self.lunch_start, "lunch_start"),
            (self.lunch_end, "lunch_end"),
        ):
            parsed = parse_hms(schedule.get(key))
            if parsed is not None and parsed.isValid():
                edit.setTime(parsed)
        days = schedule.get("days") or []
        by_weekday = {}
        for day in days:
            if isinstance(day, dict):
                try:
                    by_weekday[int(day.get("weekday"))] = day
                except (TypeError, ValueError):
                    continue
        for weekday in range(7):
            day = by_weekday.get(weekday, {})
            is_workday = str(day.get("kind") or DAY_OFF) == WORKDAY
            norm = int(day.get("norm_minutes") or 0)
            check = self.day_checks[weekday]
            check.setChecked(is_workday)
            spin = self.day_norms[weekday]
            spin.setValue(norm if is_workday else 0)
            spin.setEnabled(is_workday)
        minimized = bool(schedule.get("start_minimized", True))
        self.start_minimized_check.setChecked(minimized)
        configure = getattr(self._autostart, "configure_start_minimized", None)
        if configure is not None:
            configure(minimized)
        if self.autostart_check is not None:
            self.autostart_check.setChecked(self._readback_autostart())
        self._update_totals()
        self._error_refresh = None
        self.error_label.setText("")
        self._set_controls_enabled(True)

    def _on_load_error(self, exc: Exception) -> None:
        self._load_in_flight = False
        self._set_controls_enabled(False)
        message = getattr(exc, "message", None) or str(exc)
        self._error_refresh = lambda: self.error_label.setText(
            tr("Не удалось загрузить настройки: {message}", message=message)
        )
        self._error_refresh()

    # ------------------------------------------------------------- collect

    def collect_schedule(self) -> dict[str, Any]:
        days = []
        for weekday in range(7):
            checked = self.day_checks[weekday].isChecked()
            days.append(
                {
                    "weekday": weekday,
                    "kind": WORKDAY if checked else DAY_OFF,
                    "norm_minutes": self.day_norms[weekday].value() if checked else 0,
                }
            )
        return {
            "work_start": self.work_start.time().toString("HH:mm:ss"),
            "work_end": self.work_end.time().toString("HH:mm:ss"),
            "lunch_start": self.lunch_start.time().toString("HH:mm:ss"),
            "lunch_end": self.lunch_end.time().toString("HH:mm:ss"),
            "start_minimized": self.start_minimized_check.isChecked(),
            "days": days,
        }

    def validate(self) -> str | None:
        if not self.work_end.time() > self.work_start.time():
            return tr("Окончание работы должно быть позже начала работы.")
        if not self.lunch_end.time() > self.lunch_start.time():
            return tr("Окончание обеда должно быть позже начала обеда.")
        for weekday in range(7):
            if self.day_checks[weekday].isChecked() and self.day_norms[weekday].value() <= 0:
                return tr(
                    "Норма для {weekday} должна быть больше 0.",
                    weekday=weekday_names()[weekday].lower(),
                )
        return None

    def _update_totals(self) -> None:
        total = sum(
            spin.value() for spin in self.day_norms if spin.isEnabled() and spin.value() > 0
        )
        self.totals_label.setText(
            tr("Норма за неделю: {norm}", norm=format_minutes(total) if total else "0")
        )

    # ---------------------------------------------------------------- save

    def save(self) -> None:
        """Валидация и PUT графика; затем применение автозапуска."""
        if self._save_in_flight or self._load_in_flight:
            return
        error = self.validate()
        if error:
            QMessageBox.warning(self, tr("Проверка данных"), error)
            return
        schedule = self.collect_schedule()
        version = self._version
        self._idempotency_key = str(uuid.uuid4())
        key = self._idempotency_key
        self._save_in_flight = True
        self._set_controls_enabled(False)
        self.executor.submit(
            lambda: self.client.put_default_settings(
                schedule, version, idempotency_key=key
            ),
            self._on_save_done,
            self._on_save_error,
        )

    def _on_save_done(self, result: Any) -> None:
        self._save_in_flight = False
        if isinstance(result, dict) and result.get("version") is not None:
            self._version = int(result["version"])
        self.settings_saved.emit(self.collect_schedule())
        if self.autostart_check is None:
            self.accept()
            return
        want = self.autostart_check.isChecked()
        self.executor.submit(
            lambda: (
                self._autostart.set_enabled(
                    want, minimized=self.start_minimized_check.isChecked()
                ),
                self._readback_autostart(),
            )[1],
            self._on_autostart_applied,
            self._on_autostart_failed,
        )

    def _on_autostart_applied(self, actual: bool) -> None:
        if self.autostart_check is not None:
            self.autostart_check.setChecked(actual)
        self.accept()

    def _on_autostart_failed(self, exc: Exception) -> None:
        # Частичный успех: график сохранён, автозапуск — нет. Явно сообщаем
        # и возвращаем чекбокс к фактическому состоянию (readback).
        actual = self._readback_autostart()
        if self.autostart_check is not None:
            self.autostart_check.setChecked(actual)
        message = getattr(exc, "message", None) or str(exc)
        QMessageBox.warning(
            self,
            tr("Частичное сохранение"),
            tr("График сохранён, но применить автозапуск не удалось: {message}", message=message),
        )
        self.accept()

    def _on_save_error(self, exc: Exception) -> None:
        self._save_in_flight = False
        self._set_controls_enabled(True)
        message = getattr(exc, "message", None) or str(exc)
        code = getattr(exc, "code", "")
        status = getattr(exc, "status", 0)
        def render_error() -> str:
            text = message
            if code and code != "UNKNOWN":
                text += " " + tr("(код {code})", code=code)
            if status == 422:
                text = tr("Конфликт версии или некорректные данные: {message}", message=text)
            return text

        self._error_refresh = lambda: self.error_label.setText(render_error())
        self._error_refresh()
        QMessageBox.critical(self, tr("Сохранение настроек"), render_error())

    # ------------------------------------------------------------- helpers

    def _readback_autostart(self) -> bool:
        if self._autostart is None:
            return False
        try:
            return self._autostart.is_enabled()
        except RuntimeError:
            return False

    def _set_controls_enabled(self, enabled: bool) -> None:
        for edit in (self.work_start, self.work_end, self.lunch_start, self.lunch_end):
            edit.setEnabled(enabled)
        for weekday in range(7):
            self.day_checks[weekday].setEnabled(enabled)
            spin = self.day_norms[weekday]
            spin.setEnabled(enabled and self.day_checks[weekday].isChecked())
        if self.start_minimized_check is not None:
            self.start_minimized_check.setEnabled(enabled)
        if self.autostart_check is not None:
            self.autostart_check.setEnabled(enabled)
        self._buttons.button(QDialogButtonBox.Ok).setEnabled(enabled)
        self._update_totals()
