"""Диалог настройки календаря исключений.

Месячный календарь (QCalendarWidget) со списком правил; текстовые подписи
особых дат вместо цветовой маркировки. Сценарии: шаблон, выходной,
рабочий день 480/405/произвольная норма, сброс исключения, перенос дня.
Также доступен предпросматриваемый импорт производственного календаря на год.
"""

from __future__ import annotations

from datetime import date

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QCalendarWidget,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QDateEdit,
    QVBoxLayout,
    QWidget,
)

WORKDAY = "WORKDAY"
DAY_OFF = "DAY_OFF"

KIND_LABELS = {
    "TEMPLATE": "Шаблон недели",
    WORKDAY: "Рабочий день",
    DAY_OFF: "Выходной",
}
SOURCE_LABELS = {"TEMPLATE": "шаблон", "OVERRIDE": "исключение"}

MONTH_NAMES = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]

WEEKDAY_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def month_label(year: int, month: int) -> str:
    return f"{MONTH_NAMES[month - 1].capitalize()} {year}"


def format_minutes(minutes: int) -> str:
    if minutes <= 0:
        return "0 ч 00 мин"
    return f"{minutes // 60} ч {minutes % 60:02d} мин"


def iso_date(qdate: QDate) -> str:
    return f"{qdate.year():04d}-{qdate.month():02d}-{qdate.day():02d}"


def rule_description(day: dict) -> str:
    """Читаемое описание правила даты из ответа /calendar/days."""
    kind = str(day.get("kind") or "")
    source = str(day.get("source") or "")
    kind_text = KIND_LABELS.get(kind, kind or "—")
    if source == "TEMPLATE" or not source:
        return f"{kind_text} (шаблон), норма {format_minutes(int(day.get('norm_minutes') or 0))}"
    comment = str(day.get("comment") or "").strip()
    suffix = f"; комментарий: {comment}" if comment else ""
    return (
        f"{kind_text} по исключению, норма "
        f"{format_minutes(int(day.get('norm_minutes') or 0))}{suffix}"
    )


class CalendarDialog(QDialog):
    """Месячная настройка календаря; все изменения через REST API."""

    def __init__(self, client, year: int, month: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.year = year
        self.month = month
        self.days: dict[str, dict] = {}

        self.setWindowTitle(f"Настройка календаря — {month_label(year, month)}")
        self.setMinimumSize(680, 560)

        layout = QVBoxLayout(self)

        self.calendar = QCalendarWidget()
        self.calendar.setGridVisible(True)
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.ISOWeekNumbers)
        self.calendar.setCurrentPage(year, month)
        self.calendar.setNavigationBarVisible(True)
        self.calendar.selectionChanged.connect(self._on_selection)
        self.calendar.currentPageChanged.connect(self._on_current_page_changed)
        self._special_format = QTextCharFormat()
        self._special_format.setFontUnderline(True)
        layout.addWidget(self.calendar)

        self.rule_label = QLabel()
        self.rule_label.setWordWrap(True)
        layout.addWidget(self.rule_label)

        editor = QGroupBox("Правило выбранной даты")
        form = QFormLayout(editor)
        self.kind_combo = QComboBox()
        self.kind_combo.addItem("Шаблон недели (без исключения)", "TEMPLATE")
        self.kind_combo.addItem("Выходной (норма 0)", DAY_OFF)
        self.kind_combo.addItem("Рабочий день", WORKDAY)
        form.addRow("Тип:", self.kind_combo)

        presets = QHBoxLayout()
        self.norm_spin = QSpinBox()
        self.norm_spin.setRange(1, 1440)
        self.norm_spin.setValue(480)
        self.norm_spin.setSuffix(" мин")
        self.btn_480 = QPushButton("480 (8 ч)")
        self.btn_405 = QPushButton("405 (6 ч 45 мин)")
        for btn in (self.btn_480, self.btn_405):
            presets.addWidget(btn)
        presets.addWidget(self.norm_spin)
        self.btn_480.clicked.connect(lambda: self.norm_spin.setValue(480))
        self.btn_405.clicked.connect(lambda: self.norm_spin.setValue(405))
        form.addRow("Норма:", presets)

        self.comment_edit = QLineEdit()
        self.comment_edit.setPlaceholderText("Пояснение (необязательно)")
        form.addRow("Комментарий:", self.comment_edit)
        layout.addWidget(editor)

        transfer_box = QGroupBox("Перенести рабочий день")
        transfer_layout = QHBoxLayout(transfer_box)
        self.transfer_source = QDateEdit(QDate(year, month, 1))
        self.transfer_target = QDateEdit(QDate(year, month, 1))
        for edit in (self.transfer_source, self.transfer_target):
            edit.setCalendarPopup(True)
            edit.setDisplayFormat("dd.MM.yyyy")
            transfer_layout.addWidget(edit)
        self.btn_transfer = QPushButton("Перенести")
        self.btn_transfer.setToolTip(
            "Исходной дате — выходной, целевой — рабочий день с нормой исходной"
        )
        transfer_layout.addWidget(self.btn_transfer)
        self.btn_transfer.clicked.connect(self._transfer)
        layout.addWidget(transfer_box)

        self.btn_import_production = QPushButton("Импорт производственного календаря на год…")
        self.btn_import_production.setToolTip(
            "Загрузить год с Consultant.ru или из PDF/HTML; предпросмотр перед изменениями"
        )
        self.btn_import_production.clicked.connect(self._open_production_import)
        layout.addWidget(self.btn_import_production)

        overrides_group = QGroupBox("Исключения месяца")
        overrides_layout = QVBoxLayout(overrides_group)
        self.overrides_list = QListWidget()
        overrides_layout.addWidget(self.overrides_list)
        layout.addWidget(overrides_group)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Reset | QDialogButtonBox.Close,
            parent=self,
        )
        buttons.button(QDialogButtonBox.Save).setText("Применить")
        buttons.button(QDialogButtonBox.Reset).setText("Сбросить исключение")
        buttons.button(QDialogButtonBox.Close).setText("Закрыть")
        buttons.accepted.connect(self._apply_rule)
        buttons.button(QDialogButtonBox.Reset).clicked.connect(self._reset_rule)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.reload()

    # --------------------------------------------------------------- data

    def selected_iso(self) -> str:
        return iso_date(self.calendar.selectedDate())

    def reload(self) -> None:
        """Перечитать календарь месяца (после мутаций и при открытии)."""
        month_str = f"{self.year:04d}-{self.month:02d}"
        self.days = {}
        for day in self.client.calendar_days(month_str):
            key = str(day.get("date") or "")
            if key:
                self.days[key] = day
        self._decorate()
        self._fill_overrides()
        self._on_selection()

    def _decorate(self) -> None:
        """Текстовые подписи особых дат в шапке ячеек календаря."""
        for day, fmt in list(self.calendar.dateTextFormat().items()):
            if fmt.toolTip() or fmt.fontUnderline():
                fmt.clearBackground()
                fmt.setFontUnderline(False)
                fmt.setToolTip("")
                self.calendar.setDateTextFormat(QDate(day), fmt)
        for key, day in self.days.items():
            if str(day.get("source") or "") != "OVERRIDE":
                continue
            y, m, d = (int(part) for part in key.split("-"))
            fmt = QTextCharFormat()
            fmt.setFontUnderline(True)
            fmt.setToolTip(rule_description(day))
            fmt.setForeground(Qt.darkBlue)
            self.calendar.setDateTextFormat(QDate(y, m, d), fmt)

    def _fill_overrides(self) -> None:
        self.overrides_list.clear()
        for key in sorted(self.days):
            day = self.days[key]
            if str(day.get("source") or "") == "OVERRIDE":
                self.overrides_list.addItem(f"{self._human_date(key)} — {rule_description(day)}")

    @staticmethod
    def _human_date(iso: str) -> str:
        y, m, d = (int(part) for part in iso.split("-"))
        weekday = WEEKDAY_SHORT[date(y, m, d).weekday()]
        return f"{d:02d}.{m:02d}.{y} ({weekday})"

    # ------------------------------------------------------------ actions

    def _open_production_import(self) -> None:
        from .production_calendar_dialog import (
            ProductionCalendarImportDialog,
            default_import_year,
        )

        dialog = ProductionCalendarImportDialog(self.client, default_import_year(self.year), self)
        if dialog.exec() == QDialog.Accepted:
            if dialog.applied_year is not None and dialog.applied_year != self.year:
                self.calendar.setCurrentPage(dialog.applied_year, self.month)
            else:
                self.reload()

    def _on_current_page_changed(self, year: int, month: int) -> None:
        """Переключение месяца или года должно загрузить именно видимые даты."""
        self.year, self.month = year, month
        self.setWindowTitle(f"Настройка календаря — {month_label(year, month)}")
        self.transfer_source.setDate(QDate(year, month, 1))
        self.transfer_target.setDate(QDate(year, month, 1))
        self.reload()

    def _on_selection(self) -> None:
        key = self.selected_iso()
        day = self.days.get(key)
        if day:
            self.rule_label.setText(f"Правило {self._human_date(key)}: {rule_description(day)}")
            source = str(day.get("source") or "TEMPLATE")
            kind = str(day.get("kind") or "")
            index = self.kind_combo.findData(source == "OVERRIDE" and kind or "TEMPLATE")
            self.kind_combo.setCurrentIndex(max(index, 0))
            self.norm_spin.setValue(max(int(day.get("norm_minutes") or 1), 1))
            self.comment_edit.setText(str(day.get("comment") or ""))
        else:
            day = self.client.calendar_day(key)
            norm = int(day.get("norm_minutes") or 0)
            self.rule_label.setText(
                f"Правило {self._human_date(key)}: стандартный график недели "
                f"(без исключения), норма {format_minutes(norm)}."
            )
            self.kind_combo.setCurrentIndex(0)

    def _apply_rule(self) -> None:
        """PUT /calendar/days/{date} — создать или заменить исключение."""
        key = self.selected_iso()
        kind = self.kind_combo.currentData()
        if kind == "TEMPLATE":
            self._reset_rule()
            return
        norm = int(self.norm_spin.value())
        if kind == DAY_OFF:
            norm = 0
        elif norm <= 0:
            QMessageBox.warning(self, "Проверка данных", "Норма рабочего дня должна быть больше 0.")
            return
        try:
            self.client.put_calendar_day(
                key, kind, norm, self.comment_edit.text().strip() or None
            )
        except Exception as exc:  # noqa: BLE001 - показываем ошибку пользователю
            QMessageBox.critical(self, "Ошибка API", str(getattr(exc, "message", exc)))
            return
        self.reload()

    def _reset_rule(self) -> None:
        """DELETE /calendar/days/{date} — вернуть дату к шаблону."""
        key = self.selected_iso()
        if key not in self.days or str(self.days[key].get("source") or "") != "OVERRIDE":
            QMessageBox.information(self, "Сброс исключения", "Для этой даты нет исключения.")
            return
        try:
            self.client.delete_calendar_day(key)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Ошибка API", str(getattr(exc, "message", exc)))
            return
        self.reload()

    def _transfer(self) -> None:
        """Перенос: атомарный POST /calendar/transfer — исходной дате DAY_OFF,
        целевой WORKDAY с нормой исходной; транзакцию обеспечивает backend."""
        source = iso_date(self.transfer_source.date())
        target = iso_date(self.transfer_target.date())
        if source == target:
            QMessageBox.warning(self, "Перенос дня", "Даты должны различаться.")
            return
        comment = self.comment_edit.text().strip() or None
        try:
            self.client.transfer_workday(source, target, comment)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Ошибка API", str(getattr(exc, "message", exc)))
            return
        self.reload()
