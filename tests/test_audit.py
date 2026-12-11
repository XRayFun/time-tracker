"""Аудит API: покрытие, целостность HMAC-цепочки и append-only ограничения."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from test_api import AUTH, make_client

from time_tracker.storage.audit import AuditTrail

UI_AUTH = {**AUTH, "User-Agent": "time-tracker-ui/0.1"}


def _interval(start: str, end: str, **extra: Any) -> dict[str, Any]:
    return {
        "start_at": f"2026-12-03T{start}:00+03:00",
        "end_at": f"2026-12-03T{end}:00+03:00",
        **extra,
    }


def _create(client: TestClient, start: str = "09:00", end: str = "10:00", **kwargs: Any):
    return client.post("/api/v1/intervals", json=_interval(start, end, **kwargs), headers=AUTH)


def _events(client: TestClient, *, limit: int = 500) -> list[dict[str, Any]]:
    response = client.get(f"/api/v1/audit/events?limit={limit}", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _restore_immutable_triggers(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END"
    )
    connection.execute(
        "CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END"
    )


def test_success_event_has_request_response_actor_and_valid_chain(tmp_path) -> None:
    client, _app, _repo = make_client(tmp_path)
    created = client.post(
        "/api/v1/intervals", json=_interval("09:00", "10:00", comment="Задача"), headers=UI_AUTH
    )
    assert created.status_code == 201, created.text

    events = _events(client)
    assert len(events) == 1
    event = events[0]
    assert event["actor"] == "ui"
    assert event["user_agent"] == "time-tracker-ui/0.1"
    assert event["action"] == "POST /api/v1/intervals"
    assert event["entity_type"] == "intervals"
    assert event["entity_id"] is None
    assert event["request"]["comment"] == "Задача"
    assert event["response"]["id"] == created.json()["id"]
    assert event["response"]["comment"] == "Задача"
    assert event["outcome"] == "SUCCESS"
    assert event["previous_hash"] == "0" * 64
    assert len(event["entry_hash"]) == 64
    assert "test-token" not in json.dumps(event, ensure_ascii=False)
    assert "Authorization" not in json.dumps(event, ensure_ascii=False)

    integrity = client.get("/api/v1/audit/integrity", headers=AUTH)
    assert integrity.status_code == 200
    assert integrity.json() == {
        "valid": True,
        "checked_events": 1,
        "last_event_id": 1,
        "last_hash": event["entry_hash"],
        "broken_event_id": None,
        "error": None,
    }
    # GET-запросы аудита не порождают новые события.
    assert len(_events(client)) == 1


def test_all_mutating_api_routes_are_audited_as_external_api(tmp_path) -> None:
    client, _app, repo = make_client(tmp_path)
    assert client.post("/api/v1/tracking/start", json={"start_at": "2026-12-03T09:00:00+03:00"}, headers=AUTH).status_code == 201
    assert client.post("/api/v1/tracking/stop", json={"end_at": "2026-12-03T10:00:00+03:00"}, headers=AUTH).status_code == 200
    assert client.post("/api/v1/tracking/toggle", json={"start_at": "2026-12-03T10:00:00+03:00"}, headers=AUTH).json()["action"] == "started"
    assert client.post("/api/v1/tracking/toggle", json={"end_at": "2026-12-03T11:00:00+03:00"}, headers=AUTH).json()["action"] == "stopped"

    created = client.post("/api/v1/intervals", json=_interval("12:00", "13:00"), headers=AUTH).json()
    assert client.patch(
        f"/api/v1/intervals/{created['id']}",
        json={"version": created["version"], "comment": "Работа"},
        headers=AUTH,
    ).status_code == 200
    assert client.delete(f"/api/v1/intervals/{created['id']}", headers=AUTH).status_code == 204
    assert client.post(f"/api/v1/intervals/{created['id']}/restore", headers=AUTH).status_code == 200

    assert client.put(
        "/api/v1/calendar/days/2026-12-12",
        json={"kind": "WORKDAY", "norm_minutes": 480, "comment": "Смена"},
        headers=AUTH,
    ).status_code == 200
    assert client.delete("/api/v1/calendar/days/2026-12-12", headers=AUTH).status_code == 204
    assert client.post(
        "/api/v1/calendar/transfer",
        json={"source_date": "2026-12-07", "target_date": "2026-12-19"},
        headers=AUTH,
    ).status_code == 200
    assert client.post(
        "/api/v1/reports/monthly", json={"month": "2026-12", "save_to_file": False}, headers=AUTH
    ).status_code == 200
    settings = client.get("/api/v1/settings/defaults", headers=AUTH).json()
    assert client.put(
        "/api/v1/settings/defaults",
        json={"version": settings["version"], "schedule": settings["schedule"]},
        headers=AUTH,
    ).status_code == 200

    events = _events(client)
    assert len(events) == 13
    assert {event["action"] for event in events} == {
        "POST /api/v1/tracking/start",
        "POST /api/v1/tracking/stop",
        "POST /api/v1/tracking/toggle",
        "POST /api/v1/intervals",
        "PATCH /api/v1/intervals/{interval_id}",
        "DELETE /api/v1/intervals/{interval_id}",
        "POST /api/v1/intervals/{interval_id}/restore",
        "PUT /api/v1/calendar/days/{day}",
        "DELETE /api/v1/calendar/days/{day}",
        "POST /api/v1/calendar/transfer",
        "POST /api/v1/reports/monthly",
        "PUT /api/v1/settings/defaults",
    }
    assert all(event["actor"] == "external_api" for event in events)
    assert all(event["outcome"] == "SUCCESS" for event in events)
    assert app_integrity(client)["valid"] is True
    # Аудит не меняет API-ответы и существующие бизнес-записи.
    assert repo.list_intervals(include_deleted=True)[1] == 3


def app_integrity(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/v1/audit/integrity", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def test_audit_cursor_paginates_older_events_without_duplicates(tmp_path) -> None:
    client, _app, _repo = make_client(tmp_path)
    assert _create(client).status_code == 201
    assert _create(client, "10:00", "11:00").status_code == 201
    assert _create(client, "11:00", "12:00").status_code == 201
    response = client.get(
        "/api/v1/audit/events?limit=2&before_id=3", headers=AUTH
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 2
    assert [event["event_id"] for event in payload["items"]] == [2, 1]
    assert app_integrity(client)["valid"] is True


def test_idempotency_replay_adds_event_without_duplicate_mutation(tmp_path) -> None:
    client, _app, repo = make_client(tmp_path)
    key = "sheets-private-key"
    headers = {**AUTH, "Idempotency-Key": key}
    first = client.post("/api/v1/intervals", json=_interval("09:00", "10:00"), headers=headers)
    replay = client.post("/api/v1/intervals", json=_interval("09:00", "10:00"), headers=headers)
    assert first.status_code == replay.status_code == 201
    assert first.json() == replay.json()
    assert repo.list_intervals()[1] == 1

    chronological = list(reversed(_events(client)))
    assert [event["outcome"] for event in chronological] == ["SUCCESS", "REPLAYED"]
    expected_digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    assert {event["idempotency_key_hash"] for event in chronological} == {expected_digest}
    assert key not in json.dumps(chronological)
    assert chronological[0]["entry_hash"] == chronological[1]["previous_hash"]
    assert app_integrity(client)["valid"] is True


def test_auth_validation_and_domain_failures_are_logged_without_changes(tmp_path) -> None:
    client, _app, repo = make_client(tmp_path)
    payload = {"start_at": "2026-12-03T09:00:00+03:00"}
    assert client.post("/api/v1/tracking/start", json=payload).status_code == 401
    assert client.post(
        "/api/v1/tracking/start", json=payload, headers={**AUTH, "Host": "evil.example"}
    ).status_code == 403
    assert client.post(
        "/api/v1/tracking/start", json={"start_at": "2026-12-03T09:00:00"}, headers=AUTH
    ).status_code == 422
    assert client.post("/api/v1/tracking/start", json=payload, headers=AUTH).status_code == 201
    assert client.post(
        "/api/v1/tracking/start", json={"start_at": "2026-12-03T10:00:00+03:00"}, headers=AUTH
    ).status_code == 409

    chronological = list(reversed(_events(client)))
    assert [event["outcome"] for event in chronological] == [
        "ERROR", "ERROR", "ERROR", "SUCCESS", "ERROR"
    ]
    assert [event["error_code"] for event in chronological] == [
        "UNAUTHORIZED", "INVALID_HOST", "VALIDATION_ERROR", None, "ACTIVE_INTERVAL_EXISTS"
    ]
    assert repo.list_intervals(include_deleted=True)[1] == 1
    assert chronological[2]["request"] == {"start_at": "2026-12-03T09:00:00"}
    assert chronological[2]["request_hash"] != "unavailable"
    assert app_integrity(client)["valid"] is True


def test_append_only_triggers_reject_update_and_delete(tmp_path) -> None:
    client, _app, repo = make_client(tmp_path)
    assert _create(client).status_code == 201
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        repo._connection.execute("UPDATE audit_events SET actor = 'forged' WHERE event_id = 1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        repo._connection.execute("DELETE FROM audit_events WHERE event_id = 1")
    assert app_integrity(client)["valid"] is True


def test_detects_row_tampering_even_after_triggers_are_recreated(tmp_path) -> None:
    client, _app, repo = make_client(tmp_path)
    assert _create(client).status_code == 201
    connection = repo._connection
    connection.execute("DROP TRIGGER audit_events_no_update")
    connection.execute("DROP TRIGGER audit_events_no_delete")
    try:
        connection.execute("UPDATE audit_events SET actor = 'forged' WHERE event_id = 1")
    finally:
        _restore_immutable_triggers(connection)

    result = app_integrity(client)
    assert result["valid"] is False
    assert result["broken_event_id"] == 1
    assert "HMAC" in result["error"]


def test_detects_deleted_middle_record_and_forged_append(tmp_path) -> None:
    client, _app, repo = make_client(tmp_path)
    assert _create(client).status_code == 201
    assert _create(client, "10:00", "11:00").status_code == 201
    connection = repo._connection
    connection.execute("DROP TRIGGER audit_events_no_delete")
    try:
        connection.execute("DELETE FROM audit_events WHERE event_id = 1")
    finally:
        _restore_immutable_triggers(connection)
    result = app_integrity(client)
    assert result["valid"] is False
    assert result["broken_event_id"] == 2

    # В новой тестовой БД добавляем поддельную строку без знания HMAC-ключа.
    client2, _app2, _repo2 = make_client(tmp_path / "forged")
    assert _create(client2).status_code == 201
    _repo2._connection.execute(
        "INSERT INTO audit_events ("
        "event_id, occurred_at, actor, user_agent, method, action, path, entity_type, entity_id, "
        "request_json, response_status, response_json, outcome, error_code, idempotency_key_hash, "
        "request_hash, previous_hash, entry_hash) "
        "SELECT event_id + 1, occurred_at, actor, user_agent, method, action, path, entity_type, entity_id, "
        "request_json, response_status, response_json, outcome, error_code, idempotency_key_hash, "
        "request_hash, entry_hash, ? FROM audit_events WHERE event_id = 1",
        ("not-a-valid-hmac",),
    )
    forged = app_integrity(client2)
    assert forged["valid"] is False
    assert forged["broken_event_id"] == 2


def test_wrong_hmac_key_fails_verification(tmp_path) -> None:
    client, app, repo = make_client(tmp_path)
    assert _create(client).status_code == 201
    wrong_key_audit = AuditTrail(repo, key=b"x" * 32, now=app.state.clock.now)
    result = wrong_key_audit.verify()
    assert result["valid"] is False
    assert result["broken_event_id"] == 1


def test_audit_failure_rolls_back_business_mutation_and_idempotency_key(tmp_path, monkeypatch) -> None:
    client, app, repo = make_client(tmp_path)

    def fail_append(_event: Any) -> None:
        raise RuntimeError("Имитация отказа хранилища аудита")

    monkeypatch.setattr(app.state.audit_trail, "append", fail_append)
    failing_client = TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    response = failing_client.post(
        "/api/v1/intervals",
        json=_interval("09:00", "10:00"),
        headers={**AUTH, "Idempotency-Key": "atomic-key"},
    )
    assert response.status_code == 500
    assert repo.list_intervals()[1] == 0
    assert repo._connection.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 0
    assert repo._connection.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_commit_failure_records_error_instead_of_false_success_flag(tmp_path, monkeypatch) -> None:
    client, _app, repo = make_client(tmp_path)
    original_connection = repo._connection

    class FailFirstCommit:
        fired = False

        def __getattr__(self, name: str) -> Any:
            return getattr(original_connection, name)

        def execute(self, sql: str, *args: Any):
            if sql == "COMMIT" and not self.fired:
                self.fired = True
                raise sqlite3.OperationalError("Имитация сбоя COMMIT")
            return original_connection.execute(sql, *args)

    monkeypatch.setattr(repo, "_conn", FailFirstCommit())
    failing_client = TestClient(client.app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    response = failing_client.post("/api/v1/intervals", json=_interval("09:00", "10:00"), headers=AUTH)
    assert response.status_code == 500
    assert repo.list_intervals()[1] == 0
    events = _events(client)
    assert len(events) == 1
    assert events[0]["outcome"] == "ERROR"
    assert events[0]["error_code"] == "INTERNAL_ERROR"
    assert events[0]["request"]["start_at"] == "2026-12-03T09:00:00+03:00"
    assert app_integrity(client)["valid"] is True


def test_chain_and_key_survive_backend_restart(tmp_path) -> None:
    client, _app, repo = make_client(tmp_path)
    assert _create(client).status_code == 201
    first_hash = _events(client)[0]["entry_hash"]
    repo.close()

    restarted, _app2, repo2 = make_client(tmp_path)
    assert _create(restarted, "10:00", "11:00").status_code == 201
    chronological = list(reversed(_events(restarted)))
    assert chronological[0]["entry_hash"] == first_hash
    assert chronological[1]["previous_hash"] == first_hash
    integrity = app_integrity(restarted)
    assert integrity["valid"] is True
    assert integrity["checked_events"] == 2
    repo2.close()


def test_sensitive_fields_are_redacted_and_large_payloads_are_digested(tmp_path) -> None:
    client, _app, _repo = make_client(tmp_path)
    # Pydantic игнорирует дополнительные поля; middleware аудита видит исходный JSON.
    created = client.post(
        "/api/v1/intervals",
        json=_interval(
            "09:00", "10:00", password="do-not-store", nested={"api_token": "also-secret"}
        ),
        headers=AUTH,
    )
    assert created.status_code == 201
    event = _events(client)[0]
    assert event["request"]["password"] == "<redacted>"
    assert event["request"]["nested"]["api_token"] == "<redacted>"
    assert "do-not-store" not in json.dumps(event)
    assert "also-secret" not in json.dumps(event)

    report = client.post(
        "/api/v1/reports/monthly", json={"month": "2026-12", "save_to_file": False}, headers=AUTH
    )
    assert report.status_code == 200
    # Контракт: тело POST /reports тоже аудируется, его итог валиден по HMAC.
    assert app_integrity(client)["valid"] is True

    from time_tracker.storage.audit import MAX_STORED_PAYLOAD, _payload_json

    packed = json.loads(_payload_json({"message": "x" * (MAX_STORED_PAYLOAD + 1)}))
    assert packed["truncated"] is True
    assert len(packed["sha256"]) == 64
    assert "x" * (MAX_STORED_PAYLOAD + 1) not in json.dumps(packed)
