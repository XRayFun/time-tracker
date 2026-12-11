"""Предпросмотр и применение годового производственного календаря в GUI."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..application.production_calendar import (
    ImportPlan,
    apply_import_plan,
    build_import_plan,
    download_consultant_calendar,
    load_calendar_file,
    load_current_year,
)
from .calendar_dialog import format_minutes, rule_description
from .i18n import language_manager, tr


class ProductionCalendarImportDialog(QDialog):
    """Импорт ничего не пишет до предпросмотра и отдельного подтверждения."""

    def __init__(self, client, year: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.plan: ImportPlan | None = None
        self.applied_year: int | None = None
        self.setWindowTitle(tr("Импорт производственного календаря"))
        self.setMinimumSize(850, 620)

        layout = QVBoxLayout(self)
        source_row = QHBoxLayout()
        self.year_label = QLabel(tr("Год:"))
        source_row.addWidget(self.year_label)
        self.year_spin = QSpinBox()
        self.year_spin.setRange(2000, 2100)
        self.year_spin.setValue(year)
        source_row.addWidget(self.year_spin)
        self.btn_site = QPushButton(tr("Предпросмотр с Consultant.ru"))
        self.btn_site.clicked.connect(self._preview_site)
        source_row.addWidget(self.btn_site)
        self.btn_choose = QPushButton(tr("Выбрать PDF / HTML…"))
        self.btn_choose.clicked.connect(self._choose_file)
        source_row.addWidget(self.btn_choose)
        layout.addLayout(source_row)

        file_row = QHBoxLayout()
        self.file_label = QLabel(tr("Локальный файл:"))
        file_row.addWidget(self.file_label)
        self.file_edit = QLineEdit()
        self.file_edit.setReadOnly(True)
        self.file_edit.setPlaceholderText(tr("Например, dist/calendar_2027.pdf"))
        file_row.addWidget(self.file_edit, 1)
        self.btn_file_preview = QPushButton(tr("Предпросмотр файла"))
        self.btn_file_preview.clicked.connect(self._preview_file)
        file_row.addWidget(self.btn_file_preview)
        layout.addLayout(file_row)

        self.explanation = QLabel(tr(
            "Источник: пятидневная рабочая неделя КонсультантПлюс. Красные даты PDF и "
            "классы holiday/weekend HTML становятся выходными, «*» сокращает норму "
            "профиля на 60 минут. Загружается только публичная страница; данные "
            "учёта времени на сайт не отправляются. Перед записью показываются все "
            "замены и сбросы существующих исключений."
        ))
        self.explanation.setWordWrap(True)
        layout.addWidget(self.explanation)

        self.summary = QLabel(tr("Выберите источник и год, затем выполните предпросмотр."))
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        self.table = QTableWidget(0, 4)
        self._set_headers()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        layout.addWidget(self.table, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.btn_apply = QPushButton(tr("Применить изменения"))
        self.btn_apply.setEnabled(False)
        self.btn_apply.clicked.connect(self._apply)
        buttons.addWidget(self.btn_apply)
        self.btn_close = QPushButton(tr("Закрыть"))
        self.btn_close.clicked.connect(self.reject)
        buttons.addWidget(self.btn_close)
        layout.addLayout(buttons)
        language_manager().language_changed.connect(self._close_outside_russian)

    def _close_outside_russian(self, code: str) -> None:
        if code != "ru":
            self.reject()

    def _set_headers(self) -> None:
        self.table.setHorizontalHeaderLabels(
            [tr("Дата"), tr("Текущее правило"), tr("После импорта"), tr("Комментарий")]
        )

    def _clear_preview(self, message: str) -> None:
        self.plan = None
        self.table.setRowCount(0)
        self.summary.setText(message)
        self.btn_apply.setEnabled(False)

    def _preview_site(self) -> None:
        year = self.year_spin.value()
        self._clear_preview(tr("Загрузка календаря {year} с Consultant.ru…", year=year))
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            production = download_consultant_calendar(year)
            self._show_production(production)
        except Exception as exc:  # noqa: BLE001 - текст ошибки показывается пользователю
            self._clear_preview(tr("Не удалось получить календарь с сайта."))
            QMessageBox.critical(self, tr("Импорт с сайта"), str(getattr(exc, "message", exc)))
        finally:
            QApplication.restoreOverrideCursor()

    def _choose_file(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self,
            tr("Производственный календарь"),
            str(Path.home()),
            "Календари (*.pdf *.html *.htm);;PDF (*.pdf);;HTML (*.html *.htm)",
        )
        if path:
            self.file_edit.setText(path)
            self._preview_file()

    def _preview_file(self) -> None:
        path = self.file_edit.text().strip()
        if not path:
            self._choose_file()
            return
        self._clear_preview(tr("Чтение файла {path}…", path=path))
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            production = load_calendar_file(path, self.year_spin.value())
            self._show_production(production)
        except Exception as exc:  # noqa: BLE001
            self._clear_preview(tr("Не удалось импортировать локальный файл."))
            QMessageBox.critical(self, tr("Импорт из файла"), str(getattr(exc, "message", exc)))
        finally:
            QApplication.restoreOverrideCursor()

    def _show_production(self, production) -> None:
        current = load_current_year(self.client, production.year)
        settings = self.client.get_default_settings()
        self.plan = build_import_plan(production, current, settings)
        self.table.setRowCount(len(self.plan.changes))
        for row, change in enumerate(self.plan.changes):
            current_rule = rule_description(change.previous)
            if change.action == "DELETE":
                target = tr(
                    "Шаблон недели, норма {norm} (сброс исключения)",
                    norm=format_minutes(change.norm_minutes),
                )
                comment = tr("Возврат к правилу профиля")
            else:
                kind = tr("Рабочий день") if change.kind == "WORKDAY" else tr("Выходной")
                target = tr("{kind} по исключению, норма {norm}", kind=kind, norm=format_minutes(change.norm_minutes))
                comment = change.comment or ""
            values = (change.day.strftime("%d.%m.%Y"), current_rule, target, comment)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(row, column, item)
        calendar = self.plan.calendar
        counts = tr(
            "{year}: {workdays} рабочих, {days_off} выходных, {shortened} сокращённых. Источник: {source}",
            year=calendar.year, workdays=calendar.workdays, days_off=calendar.days_off,
            shortened=calendar.shortened_days, source=calendar.source,
        )
        changes = tr(
            "Изменить исключения: {put}; сбросить к шаблону: {delete}; уже соответствует: {unchanged}",
            put=self.plan.put_count, delete=self.plan.delete_count, unchanged=self.plan.unchanged,
        )
        self.summary.setText(counts + "\n" + changes)
        self.btn_apply.setEnabled(bool(self.plan.changes))
        self.btn_apply.setText(
            tr("Применить {count} изменений", count=len(self.plan.changes))
            if self.plan.changes else tr("Изменения не требуются")
        )

    def _apply(self) -> None:
        if not self.plan or not self.plan.changes:
            return
        total = len(self.plan.changes)
        answer = QMessageBox.question(
            self,
            tr("Подтверждение импорта"),
            tr(
                "Обновить календарь {year}?\n\nСоздать или заменить исключения: {put}.\n"
                "Сбросить существующие исключения к шаблону: {delete}.\n"
                "Конфликтующие ручные правила на этих датах будут заменены.",
                year=self.plan.calendar.year, put=self.plan.put_count, delete=self.plan.delete_count,
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self.btn_apply.setEnabled(False)
        self.btn_site.setEnabled(False)
        self.btn_file_preview.setEnabled(False)
        self.btn_choose.setEnabled(False)
        applied = 0

        def progress(count: int) -> None:
            nonlocal applied
            applied = count
            self.summary.setText(tr("Применено {applied} из {total} изменений…", applied=count, total=total))
            QApplication.processEvents()

        try:
            apply_import_plan(self.client, self.plan, on_applied=progress)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(
                self,
                tr("Импорт не завершён"),
                tr(
                    "Применено {applied} из {total} изменений: {message}\n"
                    "После устранения ошибки повторите предпросмотр: уже совпадающие даты "
                    "будут пропущены, остальные можно применить повторно.",
                    applied=applied, total=total, message=getattr(exc, "message", exc),
                ),
            )
            self.btn_apply.setEnabled(True)
            self.btn_site.setEnabled(True)
            self.btn_file_preview.setEnabled(True)
            self.btn_choose.setEnabled(True)
            return
        self.summary.setText(tr("Импорт завершён: {count} изменений.", count=applied))
        self.applied_year = self.plan.calendar.year
        self.accept()


def default_import_year(current_page_year: int) -> int:
    """При открытии диалога предложить ближайший будущий год."""
    return max(date.today().year, current_page_year) + 1
