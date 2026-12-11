"""Диалог создания и редактирования рабочего интервала.

Ввод московского времени; записываемые значения всегда с явным смещением +03:00.
Создание через POST /intervals возможно только для закрытого интервала.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from PySide6.QtCore import QDate, QTime, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QLabel,
    QDateEdit,
    QTimeEdit,
    QLineEdit,
    QVBoxLayout,
)

from time_tracker.domain.models import INTERVAL_COMMENT_MAX_LENGTH

from .i18n import configure_date_widget, format_date, language_manager, tr

MOSCOW_OFFSET = timedelta(hours=3)
ISO_MOSCOW = "%Y-%m-%dT%H:%M:%S+03:00"


def format_moscow_iso(value: datetime) -> str:
    """ISO-строка с +03:00; наивные значения считаются московскими."""
    return value.strftime(ISO_MOSCOW)


def parse_moscow_iso(value: str) -> datetime:
    """Наивный datetime из ISO-строки backend (+03:00 отбрасывается)."""
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=None)


def parse_hms(value: str | None) -> tuple[int, int, int] | None:
    """'HH:MM:SS' (допустимо HH:MM) -> (h, m, s); иначе None."""
    if not value:
        return None
    try:
        parts = [int(part) for part in str(value).split(":")]
        while len(parts) < 3:
            parts.append(0)
        return parts[0], parts[1], parts[2]
    except ValueError:
        return None


class IntervalDialog(QDialog):
    """Ввод начала и окончания интервала в московском времени.

    Режим добавления (create): интервал обязан быть закрыт (чекбокс
    «Закрыть интервал» нельзя снять). Режим редактирования: оригинальные
    значения и ``version`` возвращаются вызывающему для PATCH.
    """

    def __init__(
        self,
        parent=None,
        *,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        version: int | None = None,
        interval_id: int | None = None,
        comment: str | None = None,
        default_work_start: str | None = None,
        default_work_end: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.interval_id = interval_id
        self.version = version
        self.is_edit = interval_id is not None
        self.setWindowTitle(
            tr("Изменить запись") if self.is_edit else tr("Добавить запись")
        )
        self.setMinimumWidth(360)

        start = start_at or datetime.now().replace(microsecond=0)
        end = end_at or (start + timedelta(hours=1))
        if start_at is None and not self.is_edit:
            # Для НОВОЙ записи применяются дефолтные границы рабочего дня из
            # настроек; при редактировании явные значения никогда не
            # перетираются дефолтами.
            ws = parse_hms(default_work_start)
            if ws is not None:
                start = start.replace(hour=ws[0], minute=ws[1], second=ws[2])
                we = parse_hms(default_work_end)
                if we is not None:
                    end_dt = start.replace(hour=we[0], minute=we[1], second=we[2])
                    end = end_dt if end_dt > start else start + timedelta(hours=1)

        layout = QVBoxLayout(self)
        self.note = QLabel(
            tr("Время московское, сохраняется со смещением +03:00.")
            if not self.is_edit
            else tr("Время московское (+03:00); изменение проверяется backend.")
        )
        self.note.setWordWrap(True)
        layout.addWidget(self.note)

        grid = QGridLayout()
        self.start_label = QLabel(tr("Начало:"))
        grid.addWidget(self.start_label, 0, 0)
        self.start_date = QDateEdit(self._qdate(start))
        self.start_date.setCalendarPopup(True)
        configure_date_widget(self.start_date)
        self.start_time = QTimeEdit(self._qtime(start))
        self.start_time.setDisplayFormat("HH:mm:ss")
        grid.addWidget(self.start_date, 0, 1)
        grid.addWidget(self.start_time, 0, 2)

        self.end_label = QLabel(tr("Окончание:"))
        grid.addWidget(self.end_label, 1, 0)
        self.end_date = QDateEdit(self._qdate(end))
        self.end_date.setCalendarPopup(True)
        configure_date_widget(self.end_date)
        self.end_time = QTimeEdit(self._qtime(end))
        self.end_time.setDisplayFormat("HH:mm:ss")
        grid.addWidget(self.end_date, 1, 1)
        grid.addWidget(self.end_time, 1, 2)

        self.closed_check = QCheckBox(tr("Закрыть интервал (окончание обязательно)"))
        self.closed_check.setChecked(end_at is not None)
        # Создание через POST /intervals допустимо только для закрытого интервала.
        self.closed_check.setEnabled(False)

        self.comment_label = QLabel(tr("Комментарий (необязательно):"))
        grid.addWidget(self.comment_label, 2, 0)
        self.comment = QLineEdit(comment or "")
        self.comment.setPlaceholderText(tr("Например, задача или результат работы"))
        self.comment.setMaxLength(INTERVAL_COMMENT_MAX_LENGTH)
        self.comment.setClearButtonEnabled(True)
        grid.addWidget(self.comment, 2, 1, 1, 2)

        self.timezone_label = QLabel(tr("Часовой пояс: UTC+03:00 (Europe/Moscow)"))
        grid.addWidget(self.timezone_label, 3, 0, 1, 3)
        layout.addLayout(grid)
        layout.addWidget(self.closed_check)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=self
        )
        self.buttons.button(QDialogButtonBox.Ok).setText(tr("Сохранить"))
        self.buttons.button(QDialogButtonBox.Cancel).setText(tr("Отмена"))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        language_manager().language_changed.connect(self._retranslate_ui)

    def _retranslate_ui(self, _code: str = "") -> None:
        self.setWindowTitle(tr("Изменить запись") if self.is_edit else tr("Добавить запись"))
        self.note.setText(
            tr("Время московское (+03:00); изменение проверяется backend.")
            if self.is_edit else tr("Время московское, сохраняется со смещением +03:00.")
        )
        self.start_label.setText(tr("Начало:"))
        self.end_label.setText(tr("Окончание:"))
        self.comment_label.setText(tr("Комментарий (необязательно):"))
        self.closed_check.setText(tr("Закрыть интервал (окончание обязательно)"))
        self.comment.setPlaceholderText(tr("Например, задача или результат работы"))
        self.timezone_label.setText(tr("Часовой пояс: UTC+03:00 (Europe/Moscow)"))
        configure_date_widget(self.start_date)
        configure_date_widget(self.end_date)
        self.buttons.button(QDialogButtonBox.Ok).setText(tr("Сохранить"))
        self.buttons.button(QDialogButtonBox.Cancel).setText(tr("Отмена"))

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _qdate(value: datetime) -> QDate:
        return QDate(value.year, value.month, value.day)

    @staticmethod
    def _qtime(value: datetime) -> QTime:
        return QTime(value.hour, value.minute, value.second)

    def _collect(self, qd: QDate, qt: QTime) -> datetime:
        return datetime(
            qd.year(), qd.month(), qd.day(), qt.hour(), qt.minute(), qt.second()
        )

    def start_value(self) -> datetime:
        return self._collect(self.start_date.date(), self.start_time.time())

    def end_value(self) -> datetime | None:
        if not self.closed_check.isChecked():
            return None
        return self._collect(self.end_date.date(), self.end_time.time())

    def comment_value(self) -> str | None:
        return self.comment.text().strip() or None

    def start_iso(self) -> str:
        return self.start_value().strftime(ISO_MOSCOW)

    def end_iso(self) -> str:
        end = self.end_value()
        return end.strftime(ISO_MOSCOW) if end else ""

    def validate(self) -> str | None:
        """Текст ошибки локальной проверки или None."""
        end = self.end_value()
        if end is None:
            return tr("Создание возможно только для закрытого интервала.")
        if end <= self.start_value():
            return tr("Окончание должно быть позже начала.")
        comment = self.comment_value()
        if comment is not None and len(comment) > INTERVAL_COMMENT_MAX_LENGTH:
            return tr(
                "Комментарий не должен превышать {count} символов.",
                count=INTERVAL_COMMENT_MAX_LENGTH,
            )
        return None

    # ------------------------------------------------------------- accept

    def accept(self) -> None:  # noqa: D102 - QDialog API
        error = self.validate()
        if error:
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.warning(self, tr("Проверка данных"), error)
            return
        super().accept()

    def date_label(self, value: datetime) -> str:
        return format_date(value)

    def default_date(self) -> date:
        return self.start_value().date()

    # Qt flags helper для читаемости кода окна
    WINDOW_FLAGS = Qt.Dialog
