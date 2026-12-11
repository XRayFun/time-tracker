"""Read-only просмотр журнала аудита: 100 событий на страницу и CSV-экспорт."""

from __future__ import annotations

import csv
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..domain.time import MOSCOW_TZ

PAGE_SIZE = 100
EXPORT_PAGE_SIZE = 500
CSV_FIELDS = (
    "event_id",
    "occurred_at",
    "actor",
    "user_agent",
    "method",
    "action",
    "path",
    "entity_type",
    "entity_id",
    "outcome",
    "response_status",
    "error_code",
    "request",
    "response",
    "idempotency_key_hash",
    "request_hash",
    "previous_hash",
    "entry_hash",
)
OUTCOME_LABELS = {"SUCCESS": "Успешно", "REPLAYED": "Повтор", "ERROR": "Ошибка"}
ACTOR_LABELS = {"ui": "GUI", "external_api": "API / агент"}
ENTITY_LABELS = {
    "tracking": "Учёт времени",
    "intervals": "Интервал",
    "calendar": "Календарь",
    "reports": "Отчёт",
    "settings": "Настройки",
}


def _csv_safe(value: Any) -> str:
    """Значение для Excel: предотвращает formula injection из текстовых полей."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    text = str(value)
    if text.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def export_audit_csv(path: Path | str, events: list[dict[str, Any]]) -> int:
    """Атомарно записать UTF-8 BOM CSV; открывается в Excel без кракозябр."""
    target = Path(path)
    temp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle, delimiter=",", lineterminator="\r\n")
            writer.writerow(CSV_FIELDS)
            for event in events:
                writer.writerow([_csv_safe(event.get(field)) for field in CSV_FIELDS])
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    finally:
        if temp.exists():
            temp.unlink(missing_ok=True)
    return len(events)


class AuditDialog(QDialog):
    """Просмотр read-only API аудита без блокировки Qt event loop."""

    def __init__(self, client: Any, executor: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.executor = executor
        self._offset = 0
        self._total = 0
        self._loading = False
        self._export_in_flight = False
        self._events: list[dict[str, Any]] = []

        self.setWindowTitle("Журнал изменений")
        self.setMinimumSize(1120, 720)
        self._build_ui()
        self.load_page(0)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        info_layout = QHBoxLayout()
        self.info_label = QLabel("Загрузка…", self)
        self.page_size_label = QLabel(f"На странице: не более {PAGE_SIZE}", self)
        self.refresh_button = QPushButton("Обновить", self)
        self.refresh_button.clicked.connect(lambda: self.load_page(self._offset))
        info_layout.addWidget(self.info_label)
        info_layout.addStretch(1)
        info_layout.addWidget(self.page_size_label)
        info_layout.addWidget(self.refresh_button)
        layout.addLayout(info_layout)

        self.table = QTableWidget(0, 8, self)
        self.table.setHorizontalHeaderLabels(
            ["№", "Время", "Действие", "Клиент", "Результат", "HTTP", "Код ошибки", "Сущность"]
        )
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._show_selected_details)
        layout.addWidget(self.table, stretch=4)

        self.details_label = QLabel("Полные данные выбранной записи", self)
        self.details = QPlainTextEdit(self)
        self.details.setReadOnly(True)
        self.details.setPlaceholderText("Выберите запись журнала")
        layout.addWidget(self.details_label)
        layout.addWidget(self.details, stretch=2)

        self.error_label = QLabel("", self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #b00020;")
        layout.addWidget(self.error_label)

        bottom = QHBoxLayout()
        self.prev_button = QPushButton("← Назад", self)
        self.next_button = QPushButton("Вперёд →", self)
        self.page_label = QLabel("Страница 1", self)
        self.export_button = QPushButton("Экспорт в CSV…", self)
        self.prev_button.clicked.connect(lambda: self.load_page(max(0, self._offset - PAGE_SIZE)))
        self.next_button.clicked.connect(lambda: self.load_page(self._offset + PAGE_SIZE))
        self.export_button.clicked.connect(self.export_csv)
        bottom.addWidget(self.export_button)
        bottom.addStretch(1)
        bottom.addWidget(self.prev_button)
        bottom.addWidget(self.page_label)
        bottom.addWidget(self.next_button)
        layout.addLayout(bottom)

        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=self)
        buttons.button(QDialogButtonBox.Close).setText("Закрыть")
        buttons.rejected.connect(self.reject)
        buttons.clicked.connect(self.accept)
        layout.addWidget(buttons)

    def load_page(self, offset: int) -> None:
        if self._loading:
            return
        self._offset = max(0, offset)
        self._loading = True
        self.error_label.setText("")
        self.info_label.setText("Загрузка…")
        self._update_navigation()
        self.executor.submit(
            lambda: self.client.audit_events(limit=PAGE_SIZE, offset=self._offset),
            self._apply_page,
            self._on_load_error,
        )

    def _apply_page(self, result: Any) -> None:
        self._loading = False
        if not isinstance(result, dict) or not isinstance(result.get("items"), list):
            self._on_load_error(ValueError("Некорректный ответ журнала"))
            return
        try:
            self._total = max(0, int(result.get("total") or 0))
            if any(not isinstance(item, dict) for item in result["items"]):
                raise TypeError("Некорректная запись журнала")
        except (TypeError, ValueError) as exc:
            self._on_load_error(exc)
            return
        self._events = list(result["items"])
        self._render_page()

    def _on_load_error(self, exc: Exception) -> None:
        self._loading = False
        message = getattr(exc, "message", None) or str(exc)
        self.error_label.setText(f"Не удалось загрузить журнал: {message}")
        self.info_label.setText("Ошибка загрузки")
        self._update_navigation()

    def _render_page(self) -> None:
        self.table.setRowCount(0)
        self.details.clear()
        for event in self._events:
            row = self.table.rowCount()
            self.table.insertRow(row)
            entity = ENTITY_LABELS.get(str(event.get("entity_type") or ""), str(event.get("entity_type") or "—"))
            entity_id = event.get("entity_id")
            if entity_id:
                entity += f" · {entity_id}"
            values = (
                event.get("event_id"),
                str(event.get("occurred_at") or "").replace("T", " "),
                event.get("action"),
                ACTOR_LABELS.get(str(event.get("actor") or ""), str(event.get("actor") or "—")),
                OUTCOME_LABELS.get(str(event.get("outcome") or ""), event.get("outcome")),
                event.get("response_status"),
                event.get("error_code") or "—",
                entity,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value if value is not None else "—"))
                if column in (0, 5):
                    item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(row, column, item)
        count = len(self._events)
        if count:
            first, last = self._offset + 1, self._offset + count
            self.info_label.setText(f"Показаны записи {first}–{last} из {self._total}")
        else:
            self.info_label.setText("Записей нет" if self._total == 0 else "На странице нет записей")
        self.page_label.setText(f"Страница {self._offset // PAGE_SIZE + 1}")
        if count:
            self.table.selectRow(0)
        self._update_navigation()

    def _update_navigation(self) -> None:
        self.prev_button.setEnabled(not self._loading and self._offset > 0)
        self.next_button.setEnabled(
            not self._loading and self._offset + len(self._events) < self._total
        )
        self.refresh_button.setEnabled(not self._loading)
        self.export_button.setEnabled(not self._loading and not self._export_in_flight and self._total > 0)

    def _show_selected_details(self) -> None:
        row = self.table.currentRow()
        if 0 <= row < len(self._events):
            self.details.setPlainText(
                json.dumps(self._events[row], ensure_ascii=False, indent=2, sort_keys=True)
            )
        else:
            self.details.clear()

    def export_csv(self) -> None:
        if self._export_in_flight or self._loading:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self,
            "Экспорт журнала изменений",
            f"audit-events-{datetime.now(MOSCOW_TZ):%Y%m%d-%H%M%S}.csv",
            "CSV (*.csv)",
        )
        if not path:
            return
        target = Path(path)
        self._export_in_flight = True
        self.error_label.setText("")
        self._update_navigation()
        self.executor.submit(
            lambda: export_audit_csv(target, self._fetch_all_events()),
            self._on_export_done,
            self._on_export_error,
        )

    def _fetch_all_events(self) -> list[dict[str, Any]]:
        """Курсор по убыванию event_id устойчив к новым записям во время экспорта."""
        events: list[dict[str, Any]] = []
        before_id: int | None = None
        while True:
            result = self.client.audit_events(limit=EXPORT_PAGE_SIZE, before_id=before_id)
            if not isinstance(result, dict) or not isinstance(result.get("items"), list):
                raise ValueError("Некорректный ответ журнала при экспорте")
            items = result["items"]
            if not items:
                break
            if any(not isinstance(event, dict) for event in items):
                raise ValueError("Некорректная запись журнала при экспорте")
            events.extend(items)
            if len(items) < EXPORT_PAGE_SIZE:
                break
            before_id = min(int(event["event_id"]) for event in items)
        return events

    def _on_export_done(self, count: int) -> None:
        self._export_in_flight = False
        self._update_navigation()
        QMessageBox.information(self, "Экспорт журнала", f"Экспортировано записей: {count}")

    def _on_export_error(self, exc: Exception) -> None:
        self._export_in_flight = False
        self._update_navigation()
        message = getattr(exc, "message", None) or str(exc)
        self.error_label.setText(f"Не удалось экспортировать журнал: {message}")
