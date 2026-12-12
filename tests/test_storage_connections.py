"""Настройка runtime-каталога, backend и UUID без внешних подключений."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from uuid import UUID

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from time_tracker.storage.config import (
    LOCAL_MODE,
    POSTGRESQL,
    REMOTE_MODE,
    SQLITE,
    load_connection,
    make_settings,
    postgres_dsn_from_environment,
    write_connection,
)
from unittest.mock import Mock

from time_tracker.ui.api_client import ApiClient
from time_tracker.ui.backend_process import BackendProcess
from time_tracker.ui.main_window import InlineExecutor
from time_tracker.ui.storage_settings import StorageSettingsWidget
from time_tracker.ui.i18n import current_language, set_language, tr

TEST_UUID = str(UUID(int=1234567))


def test_connection_file_roundtrip_without_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("TIME_TRACKER_HOME", raising=False)
    settings = make_settings(
        tmp_path / "runtime",
        mode=LOCAL_MODE,
        backend_url="http://127.0.0.1:8765/api/v1",
        database_backend=SQLITE,
    )
    path = tmp_path / "bootstrap" / "connection.json"
    write_connection(settings, path)
    restored = load_connection(path)
    assert restored.runtime_directory == settings.runtime_directory
    assert restored.backend_url == settings.backend_url
    text = path.read_text(encoding="utf-8")
    assert "password" not in text
    assert "TIME_TRACKER_PG_DSN" not in text
    assert "dsn" not in text.lower()
    assert restored.to_dict()["version"] == 1


def test_remote_requires_https_and_postgres_requires_verified_tls(tmp_path):
    with pytest.raises(ValueError, match="loopback"):
        make_settings(tmp_path, backend_url="http://central.example.test/api/v1")
    with pytest.raises(ValueError, match="HTTPS"):
        make_settings(
            tmp_path,
            mode=REMOTE_MODE,
            backend_url="http://central.example.test/api/v1",
        )
    remote = make_settings(
        tmp_path,
        mode=REMOTE_MODE,
        backend_url="https://central.example.test/api/v1",
        database_backend=POSTGRESQL,
    )
    assert remote.backend_url == "https://central.example.test/api/v1"
    verified = {
        "TIME_TRACKER_PG_DSN": "postgresql://user:secret@db.example.test/time_tracker?sslmode=verify-full"
    }
    assert postgres_dsn_from_environment(verified) == verified["TIME_TRACKER_PG_DSN"]
    with pytest.raises(ValueError, match="verify-full"):
        postgres_dsn_from_environment({
            "TIME_TRACKER_PG_DSN": "postgresql://user:secret@db.example.test/time_tracker?sslmode=disable"
        })
    # Локальный PostgreSQL допускается без выдачи сетевого сертификата.
    local = {
        "TIME_TRACKER_PG_DSN": "host=localhost dbname=time_tracker user=postgres password=dummy"
    }
    assert postgres_dsn_from_environment(local) == local["TIME_TRACKER_PG_DSN"]
    with pytest.raises(ValueError, match="TIME_TRACKER_PG_DSN"):
        postgres_dsn_from_environment({})


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
    app.processEvents()


@pytest.fixture(autouse=True)
def restore_language(qapp):
    set_language("ru")
    yield
    set_language("ru")


def test_storage_widget_saves_directory_mode_and_uuid(tmp_path, qapp, monkeypatch):
    class Client:
        token = "dummy-test-token"
        installation_id = TEST_UUID

    config_path = tmp_path / "bootstrap" / "connection.json"
    identity_path = tmp_path / "identity" / "installation-id"
    widget = StorageSettingsWidget(
        Client(),
        InlineExecutor(),
        config_file=config_path,
        connection=make_settings(tmp_path),
        identity_file=identity_path,
    )
    try:
        assert UUID(widget.installation_code.text())

        widget.directory_edit.setText(str(tmp_path / "another-runtime"))
        widget.mode_combo.setCurrentIndex(widget.mode_combo.findData(REMOTE_MODE))
        widget.url_edit.setText("https://central.example.test/api/v1")
        assert widget.database_combo.isEnabled() is False
        assert widget.database_combo.isHidden()
        assert widget.database_label.isHidden()
        assert not widget.api_info.isHidden()
        assert "HTTPS REST API" in widget.api_info.text()
        assert "SQLite" not in widget.api_info.text()
        saved = widget.save_connection()
        assert saved is not None
        restored = load_connection(config_path)
        assert saved is not None and restored == saved
        assert restored.mode == REMOTE_MODE
        assert restored.runtime_directory == (tmp_path / "another-runtime").resolve()
        assert not (tmp_path / "another-runtime").exists()
        assert "dummy-test-token" not in config_path.read_text(encoding="utf-8")

        set_language("en")
        assert current_language() == "en"
        assert widget.title() == "Storage and connection"
        widget._copy_installation()
        assert qapp.clipboard().text() == widget.installation_code.text()

        monkeypatch.setattr(
            widget,
            "_probe",
            lambda *_args: ("postgresql", TEST_UUID),
        )
        widget.test_connection()
        qapp.processEvents()
        assert widget.status.text() == tr(
            "Подключено. БД: {database}; UUID: {installation}",
            database="postgresql",
            installation=TEST_UUID,
        )
        def failed_probe(*_args):
            raise ConnectionError("offline")
        monkeypatch.setattr(widget, "_probe", failed_probe)
        widget.test_connection()
        qapp.processEvents()
        assert widget.status.text() == "Connection failed: offline"
        assert widget.test_button.isEnabled()
        assert "HTTPS REST API" in widget.api_info.text()
        widget.mode_combo.setCurrentIndex(widget.mode_combo.findData(LOCAL_MODE))
        assert not widget.database_combo.isHidden()
        assert not widget.database_label.isHidden()
        assert widget.api_info.isHidden()
    finally:
        widget.deleteLater()


def test_remote_mode_never_starts_second_local_backend(monkeypatch):
    process = BackendProcess("https://central.example.test/api/v1", start_local=False)
    monkeypatch.setattr(process, "is_healthy", lambda: False)
    monkeypatch.setattr(process, "_spawn", lambda: pytest.fail("Неожиданный запуск локального backend"))
    assert process.ensure_running() is False


def test_pg_migrator_reads_hex_and_binary_audit_keys(tmp_path):
    path = Path(__file__).parents[1] / "scripts" / "migrate_to_postgres.py"
    spec = importlib.util.spec_from_file_location("migration_audit_key_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    expected = bytes(range(32))
    file_path = tmp_path / "audit-key"
    file_path.write_text(expected.hex() + "\n", encoding="ascii")
    assert module.read_audit_key(file_path) == expected
    binary = bytes([255]) * 32
    file_path.write_bytes(binary)
    assert module.read_audit_key(file_path) == binary


def test_client_installation_endpoint_uses_public_request_method(monkeypatch):
    client = ApiClient("http://unit.test/api/v1", installation_id=TEST_UUID)
    request = Mock(return_value={"installation_id": TEST_UUID})
    monkeypatch.setattr(client, "request", request)
    assert client.installation() == {"installation_id": TEST_UUID}
    request.assert_called_once_with("GET", "installation")
