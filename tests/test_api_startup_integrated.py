from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from time_tracker.api.app import create_app
from time_tracker.domain.time import FrozenClock, parse_moscow_datetime
from time_tracker.storage.backups import BackupManager
from time_tracker.storage.repository import SQLiteRepository

TOKEN = "startup-contract-token"
HOST = {"Host": "127.0.0.1"}
AUTH = {**HOST, "Authorization": f"Bearer {TOKEN}"}


@pytest.mark.integration
def test_default_startup_creates_database_token_and_one_daily_backup(tmp_path) -> None:
    clock = FrozenClock(parse_moscow_datetime("2026-12-03T12:00:00+03:00"))
    first = create_app(clock=clock, project_dir=tmp_path)
    try:
        assert (tmp_path / "data" / "time-tracker.db").is_file()
        assert (tmp_path / "data" / "api-token").is_file()
        assert (tmp_path / "data" / "audit-key").is_file()
        backups = BackupManager(
            tmp_path / "data" / "time-tracker.db",
            tmp_path / "data" / "backups",
            now=clock.now,
        ).list_backups()
        assert len(backups) == 1
    finally:
        first.state.repository.close()

    second = create_app(clock=clock, project_dir=tmp_path)
    try:
        backups = BackupManager(
            tmp_path / "data" / "time-tracker.db",
            tmp_path / "data" / "backups",
            now=clock.now,
        ).list_backups()
        assert len(backups) == 1
        with TestClient(second, headers=HOST) as client:
            assert client.get("/api/v1/health").status_code == 200
    finally:
        second.state.repository.close()


def _app(tmp_path):
    clock = FrozenClock(parse_moscow_datetime("2026-12-03T12:00:00+03:00"))
    repository = SQLiteRepository(tmp_path / "test.db", now=clock.now)
    repository.initialize()
    return create_app(repository=repository, clock=clock, token=TOKEN, project_dir=tmp_path)


@pytest.mark.integration
def test_openapi_describes_local_bearer_and_real_transfer_route(tmp_path) -> None:
    app = _app(tmp_path)
    with TestClient(app, headers=HOST) as client:
        assert client.get("/openapi.json").status_code == 401
        response = client.get("/openapi.json", headers=AUTH)
        assert response.status_code == 200
        schema = response.json()
        assert "LocalBearer" in schema["components"]["securitySchemes"]
        assert schema["paths"]["/api/v1/health"]["get"]["security"] == []
        assert schema["paths"]["/api/v1/tracking/start"]["post"]["security"] == [{"LocalBearer": []}]
        assert "post" in schema["paths"]["/api/v1/calendar/transfer"]
        assert client.get("/docs").status_code == 401
        assert client.get("/docs", headers=AUTH).status_code == 200


@pytest.mark.integration
def test_api_returns_readable_russian_errors_and_object_validation_details(tmp_path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        invalid_host = client.get("/api/v1/health", headers={"Host": "evil.example"})
        assert invalid_host.status_code == 403
        assert invalid_host.json()["error"]["message"] == "Доступ разрешён только с локальной машины"

        invalid_time = client.post(
            "/api/v1/tracking/start",
            headers=AUTH,
            json={"start_at": "2026-12-03T09:00:00"},
        )
        assert invalid_time.status_code == 422
        error = invalid_time.json()["error"]
        assert error["message"] == "Некорректный запрос"
        assert isinstance(error["details"], dict)
        assert error["details"]["fields"]
