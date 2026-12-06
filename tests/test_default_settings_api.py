"""Контракт-тесты профиля настроек: GET/PUT /api/v1/settings/defaults.

Использует собственную фабрику репозитория: реальный SQLiteRepository для
интервалов/идемпотентности/исключений + in-memory слой настроек (методы
get_default_settings / update_default_settings / get_default_schedule по
контракту, реализуемому storage-агентом).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from time_tracker.api.app import create_app
from time_tracker.domain.errors import ConflictError
from time_tracker.domain.schedule import WorkSchedule
from time_tracker.domain.settings import DefaultSchedule, DefaultSettingsEnvelope
from time_tracker.domain.time import MOSCOW_TZ, FrozenClock
from time_tracker.storage.repository import SQLiteRepository

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 3, 20, 0, 0, tzinfo=MOSCOW_TZ)  # четверг

SETTINGS_PATH = "/api/v1/settings/defaults"


class SettingsBackedRepository:
    """SQLiteRepository + in-memory настройки по контракту профиля."""

    def __init__(self, inner: SQLiteRepository, now: Any) -> None:
        self._inner = inner
        self._now = now
        self._envelope = DefaultSettingsEnvelope(
            schedule=DefaultSchedule.default(),
            version=1,
            updated_at=now(),
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_default_settings(self) -> DefaultSettingsEnvelope:
        return self._envelope

    def get_default_schedule(self) -> DefaultSchedule:
        return self._envelope.schedule

    def update_default_settings(
        self,
        schedule: DefaultSchedule,
        expected_version: int,
        updated_at: Any = None,
    ) -> DefaultSettingsEnvelope:
        if expected_version != self._envelope.version:
            raise ConflictError(
                "Версия настроек устарела: профиль изменён другим запросом",
                code="SETTINGS_VERSION_CONFLICT",
                details={"expected_version": expected_version},
            )
        stamp = updated_at if updated_at is not None else self._now()
        self._envelope = DefaultSettingsEnvelope(
            schedule=schedule,
            version=self._envelope.version + 1,
            updated_at=stamp,
        )
        return self._envelope


def make_client(tmp_path) -> tuple[TestClient, SettingsBackedRepository]:
    clock = FrozenClock(NOW)
    inner = SQLiteRepository(
        tmp_path / "data" / "time-tracker.db",
        now=clock.now,
        backup_dir=tmp_path / "data" / "backups",
    )
    inner.initialize()
    repo = SettingsBackedRepository(inner, clock.now)
    app = create_app(repository=repo, clock=clock, token=TOKEN, project_dir=tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1")
    return client, repo


def default_payload(**overrides: Any) -> dict[str, Any]:
    """Тело PUT с дефолтным профилем; переопределения — по индексу дня."""
    days = [
        {"weekday": 0, "kind": "WORKDAY", "norm_minutes": 480},
        {"weekday": 1, "kind": "WORKDAY", "norm_minutes": 480},
        {"weekday": 2, "kind": "WORKDAY", "norm_minutes": 480},
        {"weekday": 3, "kind": "WORKDAY", "norm_minutes": 480},
        {"weekday": 4, "kind": "WORKDAY", "norm_minutes": 405},
        {"weekday": 5, "kind": "DAY_OFF", "norm_minutes": 0},
        {"weekday": 6, "kind": "DAY_OFF", "norm_minutes": 0},
    ]
    for day in days:
        day.update(overrides.get(day["weekday"], {}))
    return {
        "version": 1,
        "schedule": {
            "work_start": "09:00:00",
            "work_end": "18:00:00",
            "lunch_start": "13:00:00",
            "lunch_end": "14:00:00",
            "days": days,
        },
    }


def envelope(response) -> dict[str, Any]:
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    return body["error"]


class TestDefaultsRead:
    def test_get_returns_legacy_default_envelope(self, tmp_path):
        client, _repo = make_client(tmp_path)
        response = client.get(SETTINGS_PATH, headers=AUTH)
        assert response.status_code == 200
        body = response.json()
        assert body["version"] == 1
        assert body["updated_at"].endswith("+03:00")
        schedule = body["schedule"]
        assert schedule["work_start"] == "09:00:00"
        assert schedule["work_end"] == "18:00:00"
        assert schedule["lunch_start"] == "13:00:00"
        assert schedule["lunch_end"] == "14:00:00"
        assert [day["norm_minutes"] for day in schedule["days"]] == [
            480, 480, 480, 480, 405, 0, 0,
        ]
        assert [day["weekday"] for day in schedule["days"]] == list(range(7))

    def test_get_requires_bearer(self, tmp_path):
        client, _repo = make_client(tmp_path)
        response = client.get(SETTINGS_PATH)
        assert response.status_code == 401
        assert envelope(response)["code"] == "UNAUTHORIZED"

    def test_openapi_declares_settings_and_bearer(self, tmp_path):
        client, _repo = make_client(tmp_path)
        schema = client.get("/openapi.json", headers=AUTH).json()
        assert SETTINGS_PATH in schema["paths"]
        operation = schema["paths"][SETTINGS_PATH]["get"]
        assert operation["security"] == [{"LocalBearer": []}]
        ref = operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("DefaultSettingsEnvelopeOut")


class TestDefaultsUpdate:
    def test_put_changes_weekday_norm_and_live_state(self, tmp_path):
        client, _repo = make_client(tmp_path)
        # Интервал сегодня (четверг) 09:00–13:00 = 4 часа.
        created = client.post(
            "/api/v1/intervals",
            json={
                "start_at": "2026-12-03T09:00:00+03:00",
                "end_at": "2026-12-03T13:00:00+03:00",
            },
            headers=AUTH,
        )
        assert created.status_code == 201

        state = client.get("/api/v1/tracking/state", headers=AUTH).json()
        assert state["today"]["norm_seconds"] == 480 * 60
        assert state["today"]["shortfall_seconds"] == 4 * 3600

        payload = default_payload()
        payload["version"] = 1
        payload["schedule"]["days"][3]["norm_minutes"] = 240  # четверг
        updated = client.put(SETTINGS_PATH, json=payload, headers=AUTH)
        assert updated.status_code == 200
        body = updated.json()
        assert body["version"] == 2
        assert body["schedule"]["days"][3]["norm_minutes"] == 240
        assert body["updated_at"].endswith("+03:00")

        state = client.get("/api/v1/tracking/state", headers=AUTH).json()
        assert state["today"]["norm_seconds"] == 240 * 60
        assert state["today"]["shortfall_seconds"] == 0

        # Календарь тоже читает новый профиль (источник TEMPLATE).
        day = client.get("/api/v1/calendar/days/2026-12-03", headers=AUTH).json()
        assert day["norm_minutes"] == 240
        assert day["source"] == "TEMPLATE"

    def test_put_keeps_existing_date_override_unaffected(self, tmp_path):
        client, _repo = make_client(tmp_path)
        override = client.put(
            "/api/v1/calendar/days/2026-12-05",
            json={"kind": "WORKDAY", "norm_minutes": 120, "comment": "Дежурство"},
            headers=AUTH,
        )
        assert override.status_code == 200

        payload = default_payload()
        payload["schedule"]["days"][3]["norm_minutes"] = 240
        assert client.put(SETTINGS_PATH, json=payload, headers=AUTH).status_code == 200

        day = client.get("/api/v1/calendar/days/2026-12-05", headers=AUTH).json()
        assert day["source"] == "OVERRIDE"
        assert day["norm_minutes"] == 120
        assert day["kind"] == "WORKDAY"

    @pytest.mark.parametrize(
        "mutation",
        [
            lambda p: p["schedule"]["days"].pop(),  # не хватает дня
            lambda p: p["schedule"]["days"][3].update(norm_minutes=2000),  # вне 1..1440
            lambda p: p["schedule"]["days"][5].update(norm_minutes=480),  # DAY_OFF с нормой
            lambda p: p["schedule"].update(work_start="25:99:00"),  # некорректное время
            lambda p: p["schedule"].update(lunch_start="15:00:00", lunch_end="14:00:00"),
            lambda p: p["schedule"]["days"][2].update(weekday=9),  # вне 0..6
            lambda p: p["schedule"]["days"][4].update(norm_minutes=True),  # bool вместо int
        ],
    )
    def test_invalid_payload_422(self, tmp_path, mutation):
        client, repo = make_client(tmp_path)
        payload = default_payload()
        mutation(payload)
        response = client.put(SETTINGS_PATH, json=payload, headers=AUTH)
        assert response.status_code == 422
        error = envelope(response)
        assert error["message"]  # русский текст ошибки от доменной модели
        assert repo.get_default_settings().version == 1

    def test_stale_version_conflict_409(self, tmp_path):
        client, _repo = make_client(tmp_path)
        first = default_payload()
        first["schedule"]["days"][3]["norm_minutes"] = 300
        assert client.put(SETTINGS_PATH, json=first, headers=AUTH).status_code == 200

        stale = default_payload()
        stale["version"] = 1  # уже 2
        stale["schedule"]["days"][3]["norm_minutes"] = 360
        response = client.put(SETTINGS_PATH, json=stale, headers=AUTH)
        assert response.status_code == 409
        error = envelope(response)
        assert error["code"] == "SETTINGS_VERSION_CONFLICT"
        assert "версия" in error["message"].lower()
        assert client.get(SETTINGS_PATH, headers=AUTH).json()["version"] == 2

    def test_missing_version_field_422(self, tmp_path):
        client, _repo = make_client(tmp_path)
        payload = default_payload()
        payload.pop("version")
        response = client.put(SETTINGS_PATH, json=payload, headers=AUTH)
        assert response.status_code == 422
        assert envelope(response)["code"] == "VALIDATION_ERROR"


class TestDefaultsIdempotency:
    def test_replay_same_key_returns_same_body_without_version_bump(self, tmp_path):
        client, _repo = make_client(tmp_path)
        payload = default_payload()
        payload["schedule"]["days"][3]["norm_minutes"] = 240
        headers = {**AUTH, "Idempotency-Key": "settings-put-1"}

        first = client.put(SETTINGS_PATH, json=payload, headers=headers)
        assert first.status_code == 200
        assert first.json()["version"] == 2

        replay = client.put(SETTINGS_PATH, json=payload, headers=headers)
        assert replay.status_code == 200
        assert replay.json() == first.json()
        assert client.get(SETTINGS_PATH, headers=AUTH).json()["version"] == 2

    def test_same_key_different_body_conflict(self, tmp_path):
        client, _repo = make_client(tmp_path)
        payload = default_payload()
        payload["schedule"]["days"][3]["norm_minutes"] = 240
        headers = {**AUTH, "Idempotency-Key": "settings-put-2"}
        assert client.put(SETTINGS_PATH, json=payload, headers=headers).status_code == 200

        other = default_payload()
        other["schedule"]["days"][4]["norm_minutes"] = 300
        response = client.put(SETTINGS_PATH, json=other, headers=headers)
        assert response.status_code == 409
        assert envelope(response)["code"] == "IDEMPOTENCY_KEY_REUSED"

    def test_invalid_payload_with_key_does_not_clobber(self, tmp_path):
        client, _repo = make_client(tmp_path)
        headers = {**AUTH, "Idempotency-Key": "settings-put-3"}

        bad = default_payload()
        bad["schedule"]["days"][3]["norm_minutes"] = 2000
        failed = client.put(SETTINGS_PATH, json=bad, headers=headers)
        assert failed.status_code == 422

        good = default_payload()
        good["schedule"]["days"][3]["norm_minutes"] = 240
        ok = client.put(SETTINGS_PATH, json=good, headers=headers)
        assert ok.status_code == 200
        assert ok.json()["version"] == 2
