"""Диалог настройки календаря исключений.

Месячный календарь (QCalendarWidget) со списком правил; текстовые подписи
особых дат вместо цветовой маркировки. Сценарии: шаблон, выходной,
рабочий день 480/405/произвольная норма, сброс исключения, перенос дня.
Также доступен предпросматриваемый импорт производственного календаря на год.
"""

from __future__ import annotations

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QTextCharFormat, QTextCursor
from .i18n import (
    configure_date_widget,
    current_language,
    format_minutes as localized_minutes,
    human_date,
    language_manager,
    month_label as localized_month_label,
    qt_locale,
    translate_label,
    tr,
)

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

def month_label(year: int, month: int) -> str:
    return localized_month_label(year, month)


def format_minutes(minutes: int) -> str:
    return localized_minutes(minutes)


def iso_date(qdate: QDate) -> str:
    return f"{qdate.year():04d}-{qdate.month():02d}-{qdate.day():02d}"


def rule_description(day: dict) -> str:
    """Читаемое описание правила даты из ответа /calendar/days."""
    kind = str(day.get("kind") or "")
    source = str(day.get("source") or "")
    kind_text = translate_label(KIND_LABELS, kind)
    norm = format_minutes(int(day.get("norm_minutes") or 0))
    if source == "TEMPLATE" or not source:
        return tr("{kind} (шаблон), норма {norm}", kind=kind_text, norm=norm)
    comment = str(day.get("comment") or "").strip()
    suffix = "; " + tr("комментарий: {comment}", comment=comment) if comment else ""
    return tr("{kind} по исключению, норма {norm}", kind=kind_text, norm=norm) + suffix


class CalendarDialog(QDialog):
    """Месячная настройка календаря; все изменения через REST API."""

    def __init__(self, client, year: int, month: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.year = year
        self.month = month
        self.days: dict[str, dict] = {}

        self.setWindowTitle(tr("Настройка календаря — {month}", month=month_label(year, month)))
        self.setMinimumSize(680, 560)

        layout = QVBoxLayout(self)

        self.calendar = QCalendarWidget()
        self.calendar.setLocale(qt_locale())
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

        editor = QGroupBox(tr("Правило выбранной даты"))
        self.editor = editor
        form = QFormLayout(editor)
        self.kind_label = QLabel(tr("Тип:"))
        self.kind_combo = QComboBox()
        self.kind_combo.addItem(tr("Шаблон недели (без исключения)"), "TEMPLATE")
        self.kind_combo.addItem(tr("Выходной (норма 0)"), DAY_OFF)
        self.kind_combo.addItem(tr("Рабочий день"), WORKDAY)
        form.addRow(self.kind_label, self.kind_combo)

        presets = QHBoxLayout()
        self.norm_spin = QSpinBox()
        self.norm_spin.setRange(1, 1440)
        self.norm_spin.setValue(480)
        self.norm_spin.setSuffix(" " + tr("мин"))
        self.btn_480 = QPushButton(tr("480 (8 ч)"))
        self.btn_405 = QPushButton(tr("405 (6 ч 45 мин)"))
        for btn in (self.btn_480, self.btn_405):
            presets.addWidget(btn)
        presets.addWidget(self.norm_spin)
        self.btn_480.clicked.connect(lambda: self.norm_spin.setValue(480))
        self.btn_405.clicked.connect(lambda: self.norm_spin.setValue(405))
        self.norm_label = QLabel(tr("Норма:"))
        form.addRow(self.norm_label, presets)

        self.comment_edit = QLineEdit()
        self.comment_edit.setPlaceholderText(tr("Пояснение (необязательно)"))
        self.comment_label = QLabel(tr("Комментарий:"))
        form.addRow(self.comment_label, self.comment_edit)
        layout.addWidget(editor)

        transfer_box = QGroupBox(tr("Перенести рабочий день"))
        self.transfer_box = transfer_box
        transfer_layout = QHBoxLayout(transfer_box)
        self.transfer_source = QDateEdit(QDate(year, month, 1))
        self.transfer_target = QDateEdit(QDate(year, month, 1))
        for edit in (self.transfer_source, self.transfer_target):
            edit.setCalendarPopup(True)
            configure_date_widget(edit)
            transfer_layout.addWidget(edit)
        self.btn_transfer = QPushButton(tr("Перенести"))
        self.btn_transfer.setToolTip(
            tr("Исходной дате — выходной, целевой — рабочий день с нормой исходной")
        )
        transfer_layout.addWidget(self.btn_transfer)
        self.btn_transfer.clicked.connect(self._transfer)
        layout.addWidget(transfer_box)

        self.btn_import_production = QPushButton(tr("Импорт производственного календаря на год…"))
        self.btn_import_production.setToolTip(
            tr("Загрузить год с Consultant.ru или из PDF/HTML; предпросмотр перед изменениями")
        )
        self.btn_import_production.clicked.connect(self._open_production_import)
        layout.addWidget(self.btn_import_production)

        overrides_group = QGroupBox(tr("Исключения месяца"))
        self.overrides_group = overrides_group
        overrides_layout = QVBoxLayout(overrides_group)
        self.overrides_list = QListWidget()
        overrides_layout.addWidget(self.overrides_list)
        layout.addWidget(overrides_group)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Reset | QDialogButtonBox.Close,
            parent=self,
        )
        buttons.button(QDialogButtonBox.Save).setText(tr("Применить"))
        buttons.button(QDialogButtonBox.Reset).setText(tr("Сбросить исключение"))
        buttons.button(QDialogButtonBox.Close).setText(tr("Закрыть"))
        buttons.accepted.connect(self._apply_rule)
        buttons.button(QDialogButtonBox.Reset).clicked.connect(self._reset_rule)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.buttons = buttons

        self._update_import_visibility()
        language_manager().language_changed.connect(self._retranslate_ui)
        self.reload()

    def _update_import_visibility(self) -> None:
        self.btn_import_production.setVisible(current_language() == "ru")

    def _retranslate_ui(self, _code: str = "") -> None:
        self.setWindowTitle(tr("Настройка календаря — {month}", month=month_label(self.year, self.month)))
        self.calendar.setLocale(qt_locale())
        self.editor.setTitle(tr("Правило выбранной даты"))
        self.kind_label.setText(tr("Тип:"))
        for index, key in enumerate(("Шаблон недели (без исключения)", "Выходной (норма 0)", "Рабочий день")):
            self.kind_combo.setItemText(index, tr(key))
        self.norm_label.setText(tr("Норма:"))
        self.norm_spin.setSuffix(" " + tr("мин"))
        self.btn_480.setText(tr("480 (8 ч)"))
        self.btn_405.setText(tr("405 (6 ч 45 мин)"))
        self.comment_label.setText(tr("Комментарий:"))
        self.comment_edit.setPlaceholderText(tr("Пояснение (необязательно)"))
        self.transfer_box.setTitle(tr("Перенести рабочий день"))
        configure_date_widget(self.transfer_source)
        configure_date_widget(self.transfer_target)
        self.btn_transfer.setText(tr("Перенести"))
        self.btn_transfer.setToolTip(
            tr("Исходной дате — выходной, целевой — рабочий день с нормой исходной")
        )
        self.btn_import_production.setText(tr("Импорт производственного календаря на год…"))
        self.btn_import_production.setToolTip(
            tr("Загрузить год с Consultant.ru или из PDF/HTML; предпросмотр перед изменениями")
        )
        self._update_import_visibility()
        self.overrides_group.setTitle(tr("Исключения месяца"))
        self.buttons.button(QDialogButtonBox.Save).setText(tr("Применить"))
        self.buttons.button(QDialogButtonBox.Reset).setText(tr("Сбросить исключение"))
        self.buttons.button(QDialogButtonBox.Close).setText(tr("Закрыть"))
        comment_draft = self.comment_edit.text()
        self._decorate()
        self._fill_overrides()
        self._on_selection()
        self.comment_edit.setText(comment_draft)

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
        return human_date(iso)

    # ------------------------------------------------------------ actions

    def _open_production_import(self) -> None:
        if current_language() != "ru":
            return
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
        self.setWindowTitle(tr("Настройка календаря — {month}", month=month_label(year, month)))
        self.transfer_source.setDate(QDate(year, month, 1))
        self.transfer_target.setDate(QDate(year, month, 1))
        self.reload()

    def _on_selection(self) -> None:
        key = self.selected_iso()
        day = self.days.get(key)
        if day:
            self.rule_label.setText(
                tr("Правило {date}: {description}", date=self._human_date(key), description=rule_description(day))
            )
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
                tr(
                    "Правило {date}: стандартный график недели (без исключения), норма {norm}.",
                    date=self._human_date(key), norm=format_minutes(norm),
                )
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
            QMessageBox.warning(self, tr("Проверка данных"), tr("Норма рабочего дня должна быть больше 0."))
            return
        try:
            self.client.put_calendar_day(
                key, kind, norm, self.comment_edit.text().strip() or None
            )
        except Exception as exc:  # noqa: BLE001 - показываем ошибку пользователю
            QMessageBox.critical(self, tr("Ошибка API"), str(getattr(exc, "message", exc)))
            return
        self.reload()

    def _reset_rule(self) -> None:
        """DELETE /calendar/days/{date} — вернуть дату к шаблону."""
        key = self.selected_iso()
        if key not in self.days or str(self.days[key].get("source") or "") != "OVERRIDE":
            QMessageBox.information(self, tr("Сброс исключения"), tr("Для этой даты нет исключения."))
            return
        try:
            self.client.delete_calendar_day(key)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, tr("Ошибка API"), str(getattr(exc, "message", exc)))
            return
        self.reload()

    def _transfer(self) -> None:
        """Перенос: атомарный POST /calendar/transfer — исходной дате DAY_OFF,
        целевой WORKDAY с нормой исходной; транзакцию обеспечивает backend."""
        source = iso_date(self.transfer_source.date())
        target = iso_date(self.transfer_target.date())
        if source == target:
            QMessageBox.warning(self, tr("Перенос дня"), tr("Даты должны различаться."))
            return
        comment = self.comment_edit.text().strip() or None
        try:
            self.client.transfer_workday(source, target, comment)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, tr("Ошибка API"), str(getattr(exc, "message", exc)))
            return
        self.reload()
