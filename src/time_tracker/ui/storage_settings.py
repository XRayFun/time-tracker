"""Настройки каталога, удалённого backend и UUID установки."""

from __future__ import annotations

from pathlib import Path
import uuid

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QComboBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..paths import data_dir
from ..storage.config import (
    LOCAL_MODE,
    POSTGRESQL,
    REMOTE_MODE,
    SQLITE,
    ConnectionSettings,
    config_path,
    load_connection,
    make_settings,
    write_connection,
)
from ..storage.identity import read_installation_id, resolve_installation_id
from .api_client import ApiClient
from .i18n import language_manager, tr


class StorageSettingsWidget(QGroupBox):
    saved = Signal()

    def __init__(
        self,
        client: ApiClient,
        executor,
        *,
        config_file: Path | None = None,
        connection: ConnectionSettings | None = None,
        identity_file: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.executor = executor
        self._client_token = getattr(client, "token", None)
        self._client_token_file = getattr(client, "_token_file", None)
        self._config_file = Path(config_file) if config_file is not None else config_path()
        self._identity_file = Path(identity_file) if identity_file is not None else data_dir() / "installation-id"
        self._connection = connection or load_connection(self._config_file)
        self._status_template: str | None = None
        self._status_arguments: dict[str, object] = {}
        self._in_flight = False

        layout = QVBoxLayout(self)
        self._grid = QGridLayout()
        self._grid.setColumnStretch(1, 1)
        row = 0
        self.installation_label = QLabel(tr("Уникальный код установки:"))
        self._grid.addWidget(self.installation_label, row, 0)
        installation_id = (
            resolve_installation_id(self._identity_file)
            if identity_file is not None
            else read_installation_id(self._identity_file)
            or getattr(client, "installation_id", None)
            or str(uuid.uuid4())
        )
        self.installation_code = QLineEdit(installation_id, self)
        self.installation_code.setReadOnly(True)
        self.copy_button = QPushButton(tr("Копировать UUID"), self)
        self.copy_button.clicked.connect(self._copy_installation)
        identity_row = QHBoxLayout()
        identity_row.addWidget(self.installation_code, 1)
        identity_row.addWidget(self.copy_button)
        self._grid.addLayout(identity_row, row, 1)
        row += 1

        self.directory_label = QLabel(tr("Каталог файлов приложения:"))
        self._grid.addWidget(self.directory_label, row, 0)
        self.directory_edit = QLineEdit(str(self._connection.runtime_directory), self)
        self.browse_button = QPushButton(tr("Обзор…"), self)
        self.browse_button.clicked.connect(self._choose_directory)
        directory_row = QHBoxLayout()
        directory_row.addWidget(self.directory_edit, 1)
        directory_row.addWidget(self.browse_button)
        self._grid.addLayout(directory_row, row, 1)
        row += 1

        self.mode_label = QLabel(tr("Тип подключения:"))
        self._grid.addWidget(self.mode_label, row, 0)
        self.mode_combo = QComboBox(self)
        self.mode_combo.addItem(tr("Локальный backend"), LOCAL_MODE)
        self.mode_combo.addItem(tr("Удалённый backend (HTTPS)"), REMOTE_MODE)
        self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(self._connection.mode)))
        self._grid.addWidget(self.mode_combo, row, 1)
        row += 1

        self.database_label = QLabel(tr("Тип базы данных:"))
        self._grid.addWidget(self.database_label, row, 0)
        self.database_combo = QComboBox(self)
        self.database_combo.addItem(tr("SQLite (файл на backend-хосте)"), SQLITE)
        self.database_combo.addItem(tr("PostgreSQL (на центральном backend-хосте)"), POSTGRESQL)
        self.database_combo.setCurrentIndex(
            max(0, self.database_combo.findData(self._connection.database_backend))
        )
        self._grid.addWidget(self.database_combo, row, 1)
        row += 1

        self.url_label = QLabel(tr("URL API:"))
        self._grid.addWidget(self.url_label, row, 0)
        self.url_edit = QLineEdit(self._connection.backend_url, self)
        self._grid.addWidget(self.url_edit, row, 1)
        layout.addLayout(self._grid)

        self.api_info = QLabel(self)
        self.api_info.setWordWrap(True)
        layout.addWidget(self.api_info)
        self.mode_hint = QLabel(self)
        self.mode_hint.setWordWrap(True)
        layout.addWidget(self.mode_hint)
        self.restart_hint = QLabel(
            tr("Параметры будут применены после перезапуска. Старые файлы не перемещаются автоматически."),
            self,
        )
        self.restart_hint.setWordWrap(True)
        layout.addWidget(self.restart_hint)
        self.security_hint = QLabel(
            tr("Пароли и токены не сохраняются в connection.json. PostgreSQL настраивается через окружение backend-хоста."),
            self,
        )
        self.security_hint.setWordWrap(True)
        layout.addWidget(self.security_hint)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        buttons = QHBoxLayout()
        self.test_button = QPushButton(tr("Проверить подключение"), self)
        self.test_button.clicked.connect(self.test_connection)
        buttons.addWidget(self.test_button)
        self.save_button = QPushButton(tr("Сохранить подключение"), self)
        self.save_button.clicked.connect(self.save_connection)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)

        self.mode_combo.currentIndexChanged.connect(self._update_mode_hint)
        self._update_mode_hint()
        language_manager().language_changed.connect(self._retranslate_ui)
        self._retranslate_ui()

    def current_settings(self) -> ConnectionSettings:
        return make_settings(
            self.directory_edit.text(),
            mode=self.mode_combo.currentData(),
            backend_url=self.url_edit.text(),
            database_backend=self.database_combo.currentData(),
        )

    def _copy_installation(self) -> None:
        QApplication.clipboard().setText(self.installation_code.text())
        self._set_status("Код скопирован.")

    def _choose_directory(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self,
            tr("Каталог файлов приложения:"),
            self.directory_edit.text(),
        )
        if path:
            self.directory_edit.setText(path)

    def save_connection(self) -> ConnectionSettings | None:
        try:
            settings = self.current_settings()
            write_connection(settings, self._config_file)
        except (ValueError, OSError) as exc:
            self._set_status("Не удалось подключиться: {message}", message=exc)
            return None
        self._connection = settings
        self._set_status("Конфигурация сохранена. Перезапустите приложение для применения.")
        self.saved.emit()
        return settings

    def test_connection(self) -> None:
        if self._in_flight:
            return
        try:
            settings = self.current_settings()
        except ValueError as exc:
            self._set_status("Не удалось подключиться: {message}", message=exc)
            return
        self._in_flight = True
        self.test_button.setEnabled(False)
        self.status.setText(tr("Проверка подключения") + "…")
        self.executor.submit(
            lambda: self._probe(
                settings,
                self._client_token,
                self._client_token_file,
                self.installation_code.text(),
            ),
            lambda result: self._deliver_result(settings, result),
            self._probe_failed,
        )

    @staticmethod
    def _probe(settings: ConnectionSettings, token, token_file, installation_id: str):
        kwargs = {"token_file": token_file} if token_file is not None else {}
        client = ApiClient(
            settings.backend_url,
            token,
            installation_id=installation_id,
            **kwargs,
        )
        health = client.health()
        identity = client.installation()
        return health.get("database_backend") or "—", identity["installation_id"]

    def _deliver_result(self, settings: ConnectionSettings, result) -> None:
        if self._in_flight:
            QTimer.singleShot(0, lambda: self._finish_probe(settings, result))

    def _probe_failed(self, error: Exception) -> None:
        if not self._in_flight:
            return
        QTimer.singleShot(0, lambda: self._finish_probe_error(error))

    def _finish_probe_error(self, error: Exception) -> None:
        self._in_flight = False
        self.test_button.setEnabled(True)
        self._set_status(
            "Не удалось подключиться: {message}",
            message=getattr(error, "message", error),
        )

    def _finish_probe(self, settings: ConnectionSettings, result) -> None:
        if not self._in_flight:
            return
        self._in_flight = False
        self.test_button.setEnabled(True)
        database, installation_id = result
        self._set_status(
            "Подключено. БД: {database}; UUID: {installation}",
            database=database,
            installation=installation_id,
        )

    def _set_status(self, template: str, **arguments: object) -> None:
        self._status_template = template
        self._status_arguments = arguments
        self.status.setText(tr(template, **arguments))

    def _update_mode_hint(self) -> None:
        remote = self.mode_combo.currentData() == REMOTE_MODE
        # Remote — это REST-клиент, а не выбор SQL-драйвера на клиенте.
        self.database_label.setVisible(not remote)
        self.database_combo.setVisible(not remote)
        self.api_info.setVisible(remote)
        self.api_info.setText(
            tr(
                "HTTPS REST API центрального backend, а не прямое подключение к базе данных. "
                "Тип БД задаётся на backend-хосте."
            )
        )
        self.mode_hint.setText(
            tr("Remote: локальный backend не запускается, БД управляется центральным хостом.")
            if remote
            else tr("SQLite (файл на backend-хосте)")
            if self.database_combo.currentData() == SQLITE
            else tr("PostgreSQL (на центральном backend-хосте)")
        )
        self.database_combo.setEnabled(not remote)

    def _retranslate_ui(self, _code: str = "") -> None:
        self.setTitle(tr("Хранилище и подключение"))
        self.installation_label.setText(tr("Уникальный код установки:"))
        self.copy_button.setText(tr("Копировать UUID"))
        self.directory_label.setText(tr("Каталог файлов приложения:"))
        self.browse_button.setText(tr("Обзор…"))
        self.mode_label.setText(tr("Тип подключения:"))
        self.mode_combo.setItemText(0, tr("Локальный backend"))
        self.mode_combo.setItemText(1, tr("Удалённый backend (HTTPS)"))
        self.database_label.setText(tr("Тип базы данных:"))
        self.database_combo.setItemText(0, tr("SQLite (файл на backend-хосте)"))
        self.database_combo.setItemText(1, tr("PostgreSQL (на центральном backend-хосте)"))
        self.url_label.setText(tr("URL API:"))
        self.restart_hint.setText(
            tr("Параметры будут применены после перезапуска. Старые файлы не перемещаются автоматически.")
        )
        self.security_hint.setText(
            tr("Пароли и токены не сохраняются в connection.json. PostgreSQL настраивается через окружение backend-хоста.")
        )
        self.test_button.setText(tr("Проверить подключение"))
        self.save_button.setText(tr("Сохранить подключение"))
        self._update_mode_hint()
        if self._status_template is not None:
            self.status.setText(tr(self._status_template, **self._status_arguments))
