"""UUID установок, namespace идемпотентности и миграция текущих записей."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from fastapi.testclient import TestClient

from time_tracker.api.app import create_app
from time_tracker.storage.audit import AuditTrail, _event_hash
from time_tracker.storage.identity import (
    INSTALLATION_HEADER,
    read_installation_id,
    resolve_installation_id,
)
from time_tracker.storage.repository import SQLiteRepository, _MIGRATIONS

INSTALLATION_A = str(UUID(int=1))
INSTALLATION_B = str(UUID(int=2))


class _TestClock:
    def __init__(self, value: datetime) -> None:
        self.current = value

    def now(self) -> datetime:
        return self.current


def test_installation_id_is_valid_persistent_and_unique(tmp_path):
    path = tmp_path / "data" / "installation-id"
    first = resolve_installation_id(path)
    assert str(UUID(first)) == first
    assert resolve_installation_id(path) == first
    assert read_installation_id(path) == first
    other = resolve_installation_id(tmp_path / "other" / "installation-id")
    assert other != first
    path.write_text("damaged", encoding="ascii")
    try:
        read_installation_id(path)
    except ValueError:
        pass
    else:
        raise AssertionError("Повреждённый UUID нельзя молча заменять")


def _shared_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("TIME_TRACKER_HOME", str(tmp_path))
    source = tmp_path / "selected-runtime"
    source.mkdir()
    (source / "connection.json").write_text(
        json.dumps({
            "version": 1,
            "runtime_directory": str(source),
            "mode": "local",
            "backend_url": "http://127.0.0.1:8765/api/v1",
            "database_backend": "sqlite",
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("TIME_TRACKER_HOME", str(source))
    repo = SQLiteRepository(
        tmp_path / "shared.db",
        backup_dir=tmp_path / "backups",
        installation_id=INSTALLATION_A,
    )
    repo.initialize()
    token = "integration-test-token"
    clock = _TestClock(datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone(timedelta(hours=3))))
    app = create_app(
        repository=repo,
        token=token,
        clock=clock,
        project_dir=tmp_path,
        audit_key=bytes(range(32)),
    )
    accessors = []
    for code in (INSTALLATION_A, INSTALLATION_B):
        client = TestClient(app)
        client.headers.update({
            "Host": "localhost",
            "Authorization": f"Bearer {token}",
            INSTALLATION_HEADER: code,
        })
        accessors.append(client)
    return accessors, repo, clock


def test_shared_clients_get_unique_active_idempotency_and_safe_stop(tmp_path, monkeypatch):
    (first, second), repo, clock = _shared_clients(tmp_path, monkeypatch)
    for client in (first, second):
        response = client.post(
            "/api/v1/tracking/start",
            json={},
            headers={"Idempotency-Key": "toggle"},
        )
        assert response.status_code == 201, response.text
        assert client.get("/api/v1/installation").json()["installation_id"] in {
            INSTALLATION_A,
            INSTALLATION_B,
        }
    # Два активных интервала в одной базе, но независимый replay для каждого.
    assert len(repo._connection.execute(
        "SELECT id FROM work_intervals WHERE end_at IS NULL AND deleted_at IS NULL"
    ).fetchall()) == 2
    keys = {
        row["key"]
        for row in repo._connection.execute("SELECT key FROM idempotency_keys").fetchall()
    }
    assert keys == {INSTALLATION_A + ":toggle", INSTALLATION_B + ":toggle"}
    repeat = client.post("/api/v1/tracking/start", json={}).status_code
    assert repeat == 409
    clock.current += timedelta(hours=1)
    stop = first.post("/api/v1/tracking/stop", json={})
    assert stop.status_code == 200, stop.text

    assert first.get("/api/v1/tracking/state").json()["active_interval"] is None
    assert second.get("/api/v1/tracking/state").json()["active_interval"] is not None
    integrity = first.get("/api/v1/audit/integrity").json()
    assert integrity["valid"] is True


def test_idempotency_same_client_key_is_isolated_between_installations(tmp_path, monkeypatch):
    (first, second), repo, _clock = _shared_clients(tmp_path, monkeypatch)
    body = {
        "start_at": "2026-12-03T09:00:00+03:00",
        "end_at": "2026-12-03T10:00:00+03:00",
        "comment": "shared historical record",
    }
    responses = [
        client.post("/api/v1/intervals", json=body, headers={"Idempotency-Key": "same-key"})
        for client in (first, second)
    ]
    assert [response.status_code for response in responses] == [201, 201], [r.text for r in responses]
    assert responses[0].json()["id"] != responses[1].json()["id"]
    # Ключ используется явно, чтобы не зависеть от toggle-идемпотентности предыдущего теста.
    keys = {row["key"] for row in repo._connection.execute("SELECT key FROM idempotency_keys").fetchall()}
    assert INSTALLATION_A + ":same-key" in keys
    assert INSTALLATION_B + ":same-key" in keys


def test_version_five_assigns_existing_rows_and_preserves_old_hmac(tmp_path):
    db = tmp_path / "existing.db"
    connection = sqlite3.connect(db)
    connection.row_factory = sqlite3.Row
    for version in (1, 2, 3, 4):
        for statement in _MIGRATIONS[version]:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, "2026-12-01T09:00:00+03:00"),
        )
    for index, deleted_at in ((1, None), (2, "2026-12-03T12:00:00+03:00")):
        connection.execute(
            "INSERT INTO work_intervals (id,start_at,end_at,created_at,updated_at,version,deleted_at,comment) "
            "VALUES (?,?,?,?,?,1,?,?)",
            (
                index, "2026-12-03T09:00:00+03:00", "2026-12-03T10:00:00+03:00",
                "2026-12-03T09:00:00+03:00", "2026-12-03T10:00:00+03:00",
                deleted_at, f"исходный комментарий {index}",
            ),
        )
    connection.execute(
        "INSERT INTO idempotency_keys (key,request_hash,status,response_body,created_at) VALUES (?,?,?,?,?)",
        ("existing-key", "request-hash", 201, '{"id":1}', "2026-12-03T09:00:00+03:00"),
    )
    key = bytes(range(32))
    audit_key = tmp_path / "audit-key"
    audit_key.write_bytes(key)
    previous = "0" * 64
    row = {
        "event_id": 1,
        "occurred_at": "2026-12-03T10:00:00+03:00", "actor": "legacy-client",
        "user_agent": None, "method": "POST", "action": "interval.create",
        "path": "/api/v1/intervals", "entity_type": "interval", "entity_id": "1",
        "request_json": "{}", "response_status": 201, "response_json": "{}",
        "outcome": "SUCCESS", "error_code": None, "idempotency_key_hash": None,
        "request_hash": "request-hash", "previous_hash": previous,
    }
    digest = _event_hash(row, key)
    connection.execute(
        "INSERT INTO audit_events (event_id,occurred_at,actor,user_agent,method,action,path,"
        "entity_type,entity_id,request_json,response_status,response_json,outcome,error_code,"
        "idempotency_key_hash,request_hash,previous_hash,entry_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, *[row[name] for name in (
            "occurred_at", "actor", "user_agent", "method", "action", "path", "entity_type", "entity_id",
            "request_json", "response_status", "response_json", "outcome", "error_code",
            "idempotency_key_hash", "request_hash", "previous_hash",
        )], digest),
    )
    connection.commit()
    connection.close()

    repo = SQLiteRepository(db, backup_dir=tmp_path / "backups", installation_id=INSTALLATION_A)
    repo.initialize()
    source_rows = repo._connection.execute(
        "SELECT id,comment,installation_id,version,deleted_at FROM work_intervals ORDER BY id"
    ).fetchall()
    assert len(source_rows) == 2
    assert all(item["installation_id"] == INSTALLATION_A for item in source_rows)
    assert [item["comment"] for item in source_rows] == [
        "исходный комментарий 1", "исходный комментарий 2",
    ]
    stored_key = repo._connection.execute("SELECT key FROM idempotency_keys").fetchone()["key"]
    assert stored_key == INSTALLATION_A + ":existing-key"
    integrity = AuditTrail(
        repo,
        key=key,
        now=lambda: datetime.fromisoformat("2026-12-03T10:00:00+03:00"),
    ).verify()
    assert integrity["valid"] is True
    assert first_backup(db.parent / "backups")
    repo.close()


def test_single_owner_calendar_and_audit_are_intentionally_shared(tmp_path, monkeypatch):
    """Один владелец делит календарь и аудит; namespace — для concurrent state."""
    (writer, other), repo, _clock = _shared_clients(tmp_path, monkeypatch)
    changed = writer.put(
        "/api/v1/calendar/days/2026-12-04",
        json={"kind": "DAY_OFF", "norm_minutes": 0, "comment": "shared installation calendar"},
    )
    assert changed.status_code == 200, changed.text
    read_back = other.get("/api/v1/calendar/days/2026-12-04")
    assert read_back.status_code == 200
    assert read_back.json()["kind"] == "DAY_OFF"
    assert read_back.json()["norm_minutes"] == 0

    # Общая цепочка владельца доступна через Bearer, UUID лишь маркирует источник.
    audit = other.get("/api/v1/audit/events")
    assert audit.status_code == 200
    events = audit.json()["items"]
    # writer — первая установка (INSTALLATION_A), поэтому её UUID сохраняется в metadata.
    assert any(event.get("installation_id") == INSTALLATION_A for event in events)
    integrity = other.get("/api/v1/audit/integrity")
    assert integrity.status_code == 200
    assert integrity.json()["valid"] is True


def first_backup(path: Path) -> bool:
    return any(path.glob("*.db"))
