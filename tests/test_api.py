"""Contract-тесты REST API time-tracker (разделы 12 и 17.3 TZ)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from time_tracker.api.app import create_app
from time_tracker.domain.time import MOSCOW_TZ, FrozenClock
from time_tracker.storage.repository import SQLiteRepository

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 3, 20, 0, 0, tzinfo=MOSCOW_TZ)


class StepClock:
    """Часы, сдвигающиеся на шаг при каждом вызове now()."""

    def __init__(self, value: datetime, step: timedelta = timedelta(minutes=30)) -> None:
        self.value = value
        self.step = step

    def now(self) -> datetime:
        current = self.value
        self.value = current + self.step
        return current


def make_client(tmp_path, clock=None) -> tuple[TestClient, FastAPI, SQLiteRepository]:
    clock = clock or FrozenClock(NOW)
    repo = SQLiteRepository(
        tmp_path / "data" / "time-tracker.db",
        now=clock.now,
        backup_dir=tmp_path / "data" / "backups",
    )
    repo.initialize()
    app = create_app(repository=repo, clock=clock, token=TOKEN, project_dir=tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1")
    return client, app, repo


@pytest.fixture
def client(tmp_path):
    test_client, _app, _repo = make_client(tmp_path)
    return test_client


def envelope(response):
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    return body["error"]


class TestAuth:
    def test_health_public(self, client):
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["timezone"] == "Europe/Moscow"
        assert body["version"]

    @pytest.mark.parametrize(
        "path", ["/api/v1/intervals", "/openapi.json", "/docs", "/api/v1/tracking/state"]
    )
    def test_protected_without_token_401(self, client, path):
        response = client.get(path)
        assert response.status_code == 401
        assert envelope(response)["code"] == "UNAUTHORIZED"

    def test_wrong_token_401(self, client):
        response = client.get("/api/v1/intervals", headers={"Authorization": "Bearer wrong"})
        assert response.status_code == 401
        assert envelope(response)["code"] == "INVALID_TOKEN"

    def test_openapi_with_token(self, client):
        response = client.get("/openapi.json", headers=AUTH)
        assert response.status_code == 200
        paths = response.json()["paths"]
        assert "/api/v1/tracking/start" in paths
        assert "/api/v1/reports/monthly" in paths
        assert "/api/v1/calendar/days/{day}" in paths
        assert "/api/v1/calendar/transfer" in paths


class TestTracking:
    def test_start_stop_cycle(self, tmp_path):
        clock = StepClock(datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW_TZ))
        client, _app, _repo = make_client(tmp_path, clock=clock)
        state = client.get("/api/v1/tracking/state", headers=AUTH).json()
        assert state["active"] is False
        assert state["active_interval"] is None

        started = client.post("/api/v1/tracking/start", headers=AUTH)
        assert started.status_code == 201
        interval = started.json()
        assert interval["active"] is True
        assert interval["end_at"] is None
        assert interval["start_at"].endswith("+03:00")

        again = client.post("/api/v1/tracking/start", headers=AUTH)
        assert again.status_code == 409
        assert envelope(again)["code"] == "ACTIVE_INTERVAL_EXISTS"

        state = client.get("/api/v1/tracking/state", headers=AUTH).json()
        assert state["active"] is True
        assert state["active_interval"]["id"] == interval["id"]
        assert state["today"]["date"] == "2026-12-03"

        stopped = client.post("/api/v1/tracking/stop", headers=AUTH)
        assert stopped.status_code == 200
        body = stopped.json()
        assert body["active"] is False
        assert body["start_at"].endswith("+03:00") and body["end_at"].endswith("+03:00")

        stop_again = client.post("/api/v1/tracking/stop", headers=AUTH)
        assert stop_again.status_code == 409
        assert envelope(stop_again)["code"] == "NO_ACTIVE_INTERVAL"

    def test_start_stop_with_explicit_times(self, client):
        started = client.post(
            "/api/v1/tracking/start",
            json={"start_at": "2026-12-03T09:00:00+03:00"},
            headers=AUTH,
        )
        assert started.status_code == 201
        assert started.json()["start_at"] == "2026-12-03T09:00:00+03:00"
        stopped = client.post(
            "/api/v1/tracking/stop",
            json={"end_at": "2026-12-03T11:30:00+03:00"},
            headers=AUTH,
        )
        assert stopped.status_code == 200
        assert stopped.json()["duration_seconds"] == 9000

    def test_toggle(self, tmp_path):
        clock = StepClock(datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW_TZ))
        client, _app, _repo = make_client(tmp_path, clock=clock)
        first = client.post("/api/v1/tracking/toggle", headers=AUTH)
        assert first.status_code == 200
        assert first.json()["action"] == "started"
        second = client.post("/api/v1/tracking/toggle", headers=AUTH)
        assert second.status_code == 200
        assert second.json()["action"] == "stopped"


class TestTimeValidation:
    @pytest.mark.parametrize(
        "value",
        [
            "2026-12-03T09:00:00",
            "2026-12-03T09:00:00Z",
            "2026-12-03T09:00:00+05:00",
            "2026-12-03T21:00:00+03:00",  # будущее относительно фиксированных часов
        ],
    )
    def test_invalid_start_times_422(self, client, value):
        response = client.post("/api/v1/tracking/start", json={"start_at": value}, headers=AUTH)
        assert response.status_code == 422
        assert envelope(response)["code"] in ("VALIDATION_ERROR", "FUTURE_TIME")

    def test_end_before_start_422(self, client):
        response = client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T12:00:00+03:00", "end_at": "2026-12-03T09:00:00+03:00"},
            headers=AUTH,
        )
        assert response.status_code == 422

    def test_missing_body_start(self, client):
        response = client.post("/api/v1/tracking/start", headers=AUTH)
        assert response.status_code == 201


class TestIntervals:
    def test_manual_create_closed_only(self, client):
        response = client.post(
            "/api/v1/intervals", json={"start_at": "2026-12-03T09:00:00+03:00"}, headers=AUTH
        )
        assert response.status_code == 422
        created = client.post(
            "/api/v1/intervals",
            json={
                "start_at": "2026-12-03T09:00:00+03:00",
                "end_at": "2026-12-03T12:00:00+03:00",
            },
            headers=AUTH,
        )
        assert created.status_code == 201
        body = created.json()
        assert body["active"] is False
        assert body["duration_seconds"] == 10800
        assert body["version"] == 1
        assert body["deleted_at"] is None
        assert body["comment"] is None

    def test_optional_comment_create_patch_and_clear(self, client):
        created = client.post(
            "/api/v1/intervals",
            json={
                "start_at": "2026-12-03T09:00:00+03:00",
                "end_at": "2026-12-03T12:00:00+03:00",
                "comment": "  Подготовка отчёта  ",
            },
            headers=AUTH,
        )
        assert created.status_code == 201
        body = created.json()
        assert body["comment"] == "Подготовка отчёта"
        fetched = client.get(f"/api/v1/intervals/{body['id']}", headers=AUTH)
        assert fetched.json()["comment"] == "Подготовка отчёта"

        preserved = client.patch(
            f"/api/v1/intervals/{body['id']}",
            json={"version": body["version"], "end_at": "2026-12-03T13:00:00+03:00"},
            headers=AUTH,
        )
        assert preserved.status_code == 200
        assert preserved.json()["comment"] == "Подготовка отчёта"
        assert preserved.json()["version"] == 2

        cleared = client.patch(
            f"/api/v1/intervals/{body['id']}",
            json={"version": 2, "comment": None},
            headers=AUTH,
        )
        assert cleared.status_code == 200
        assert cleared.json()["comment"] is None
        listed = client.get("/api/v1/intervals", headers=AUTH).json()
        assert listed["items"][0]["comment"] is None

    def test_comment_length_limit(self, client):
        response = client.post(
            "/api/v1/intervals",
            json={
                "start_at": "2026-12-03T09:00:00+03:00",
                "end_at": "2026-12-03T12:00:00+03:00",
                "comment": "x" * 501,
            },
            headers=AUTH,
        )
        assert response.status_code == 422
        assert envelope(response)["code"] == "VALIDATION_ERROR"

    def test_overlap_409(self, client):
        client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T09:00:00+03:00", "end_at": "2026-12-03T12:00:00+03:00"},
            headers=AUTH,
        )
        response = client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T11:00:00+03:00", "end_at": "2026-12-03T13:00:00+03:00"},
            headers=AUTH,
        )
        assert response.status_code == 409
        error = envelope(response)
        assert error["code"] == "INTERVAL_OVERLAP"
        assert error["details"]["conflicting_interval_ids"] == [1]
        touching = client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T12:00:00+03:00", "end_at": "2026-12-03T13:00:00+03:00"},
            headers=AUTH,
        )
        assert touching.status_code == 201

    def test_patch_version_flow(self, client):
        created = client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T09:00:00+03:00", "end_at": "2026-12-03T12:00:00+03:00"},
            headers=AUTH,
        ).json()
        missing = client.patch(
            f"/api/v1/intervals/{created['id']}", json={"end_at": "2026-12-03T13:00:00+03:00"}, headers=AUTH
        )
        assert missing.status_code == 422
        stale = client.patch(
            f"/api/v1/intervals/{created['id']}",
            json={"version": 99, "end_at": "2026-12-03T13:00:00+03:00"},
            headers=AUTH,
        )
        assert stale.status_code == 409
        assert envelope(stale)["code"] == "VERSION_CONFLICT"
        patched = client.patch(
            f"/api/v1/intervals/{created['id']}",
            json={"version": 1, "end_at": "2026-12-03T13:00:00+03:00"},
            headers=AUTH,
        )
        assert patched.status_code == 200
        assert patched.json()["version"] == 2
        assert patched.json()["duration_seconds"] == 14400

    def test_get_404(self, client):
        response = client.get("/api/v1/intervals/777", headers=AUTH)
        assert response.status_code == 404
        assert envelope(response)["code"] == "INTERVAL_NOT_FOUND"

    def test_delete_and_restore(self, client):
        created = client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T09:00:00+03:00", "end_at": "2026-12-03T12:00:00+03:00"},
            headers=AUTH,
        ).json()
        deleted = client.delete(f"/api/v1/intervals/{created['id']}", headers=AUTH)
        assert deleted.status_code == 204
        listed = client.get("/api/v1/intervals", headers=AUTH).json()
        assert listed["total"] == 0
        with_deleted = client.get("/api/v1/intervals?include_deleted=true", headers=AUTH).json()
        assert with_deleted["total"] == 1
        assert with_deleted["items"][0]["deleted_at"] is not None
        restored = client.post(f"/api/v1/intervals/{created['id']}/restore", headers=AUTH)
        assert restored.status_code == 200
        assert restored.json()["deleted_at"] is None
        assert restored.json()["version"] == created["version"] + 2
        repeat = client.post(f"/api/v1/intervals/{created['id']}/restore", headers=AUTH)
        assert repeat.status_code == 409
        assert envelope(repeat)["code"] == "INTERVAL_NOT_DELETED"
        second_delete = client.delete(f"/api/v1/intervals/{created['id']}", headers=AUTH)
        assert second_delete.status_code == 204
        third_delete = client.delete(f"/api/v1/intervals/{created['id']}", headers=AUTH)
        assert third_delete.status_code == 404

    def test_filters(self, client):
        client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-11-30T23:00:00+03:00", "end_at": "2026-12-01T02:00:00+03:00"},
            headers=AUTH,
        )
        client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T09:00:00+03:00", "end_at": "2026-12-03T12:00:00+03:00"},
            headers=AUTH,
        )
        december = client.get("/api/v1/intervals?month=2026-12", headers=AUTH).json()
        assert december["total"] == 2
        november = client.get("/api/v1/intervals?month=2026-11", headers=AUTH).json()
        assert november["total"] == 1
        bad_month = client.get("/api/v1/intervals?month=2026-13", headers=AUTH)
        assert bad_month.status_code == 400
        assert envelope(bad_month)["code"] == "INVALID_MONTH"
        ranged = client.get("/api/v1/intervals?from=2026-12-03&to=2026-12-03", headers=AUTH).json()
        assert ranged["total"] == 1
        bad_range = client.get("/api/v1/intervals?from=2026-12-04&to=2026-12-01", headers=AUTH)
        assert bad_range.status_code == 400
        assert envelope(bad_range)["code"] == "INVALID_RANGE"
        paged = client.get("/api/v1/intervals?limit=1&offset=1", headers=AUTH).json()
        assert paged["total"] == 2
        assert len(paged["items"]) == 1
        assert paged["items"][0]["id"] == 1
        over_limit = client.get("/api/v1/intervals?limit=501", headers=AUTH)
        assert over_limit.status_code == 422

    def test_active_filter(self, client):
        client.post("/api/v1/tracking/start", headers=AUTH)
        active = client.get("/api/v1/intervals?active=true", headers=AUTH).json()
        assert active["total"] == 1
        assert active["items"][0]["active"] is True
        closed = client.get("/api/v1/intervals?active=false", headers=AUTH).json()
        assert closed["total"] == 0


class TestIdempotency:
    def test_replay_same_key_same_body(self, client):
        first = client.post(
            "/api/v1/tracking/start",
            json={},
            headers={**AUTH, "Idempotency-Key": "key-1"},
        )
        assert first.status_code == 201
        replay = client.post(
            "/api/v1/tracking/start",
            json={},
            headers={**AUTH, "Idempotency-Key": "key-1"},
        )
        assert replay.status_code == 201
        assert replay.json() == first.json()
        listed = client.get("/api/v1/intervals", headers=AUTH).json()
        assert listed["total"] == 1

    def test_reused_key_different_body_409(self, client):
        client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T09:00:00+03:00", "end_at": "2026-12-03T12:00:00+03:00"},
            headers={**AUTH, "Idempotency-Key": "key-2"},
        )
        conflict = client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T10:00:00+03:00", "end_at": "2026-12-03T11:00:00+03:00"},
            headers={**AUTH, "Idempotency-Key": "key-2"},
        )
        assert conflict.status_code == 409
        assert envelope(conflict)["code"] == "IDEMPOTENCY_KEY_REUSED"


class TestCalendar:
    def test_put_get_delete_day(self, client):
        empty = client.get("/api/v1/calendar/days/2026-12-12", headers=AUTH).json()
        assert empty["source"] == "TEMPLATE"
        assert empty["kind"] == "DAY_OFF"

        put = client.put(
            "/api/v1/calendar/days/2026-12-12",
            json={"kind": "WORKDAY", "norm_minutes": 480, "comment": "Рабочая суббота"},
            headers=AUTH,
        )
        assert put.status_code == 200
        body = put.json()
        assert body["source"] == "OVERRIDE"
        assert body["kind"] == "WORKDAY"
        assert body["norm_minutes"] == 480
        assert body["comment"] == "Рабочая суббота"

        invalid = client.put(
            "/api/v1/calendar/days/2026-12-12",
            json={"kind": "WORKDAY", "norm_minutes": 1441},
            headers=AUTH,
        )
        assert invalid.status_code == 422
        day_off_norm = client.put(
            "/api/v1/calendar/days/2026-12-13",
            json={"kind": "DAY_OFF", "norm_minutes": 480},
            headers=AUTH,
        )
        assert day_off_norm.status_code == 422

        month = client.get("/api/v1/calendar/days?month=2026-12", headers=AUTH).json()
        assert month["month"] == "2026-12"
        assert len(month["days"]) == 31
        overridden = [day for day in month["days"] if day["source"] == "OVERRIDE"]
        assert [day["date"] for day in overridden] == ["2026-12-12"]

        reset = client.delete("/api/v1/calendar/days/2026-12-12", headers=AUTH)
        assert reset.status_code == 204
        assert client.get("/api/v1/calendar/days/2026-12-12", headers=AUTH).json()["source"] == "TEMPLATE"
        missing = client.delete("/api/v1/calendar/days/2026-12-12", headers=AUTH)
        assert missing.status_code == 404

    def test_month_validation(self, client):
        response = client.get("/api/v1/calendar/days?month=12-2026", headers=AUTH)
        assert response.status_code == 400
        assert envelope(response)["code"] == "INVALID_MONTH"

    def test_bad_date_path_422(self, client):
        response = client.get("/api/v1/calendar/days/not-a-date", headers=AUTH)
        assert response.status_code == 422

    def test_transfer_day(self, client):
        response = client.post(
            "/api/v1/calendar/transfer",
            json={"source_date": "2026-12-07", "target_date": "2026-12-12", "comment": "Перенос"},
            headers=AUTH,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["source"]["kind"] == "DAY_OFF"
        assert body["source"]["norm_minutes"] == 0
        assert body["target"]["kind"] == "WORKDAY"
        assert body["target"]["norm_minutes"] == 480
        same = client.post(
            "/api/v1/calendar/transfer",
            json={"source_date": "2026-12-07", "target_date": "2026-12-07"},
            headers=AUTH,
        )
        assert same.status_code == 422
        assert envelope(same)["code"] == "TRANSFER_SAME_DATE"


class TestReports:
    def test_report_current_month_interim(self, client):
        client.post(
            "/api/v1/intervals",
            json={"start_at": "2026-12-03T09:00:00+03:00", "end_at": "2026-12-03T12:00:00+03:00"},
            headers=AUTH,
        )
        response = client.post(
            "/api/v1/reports/monthly", json={"month": "2026-12"}, headers=AUTH
        )
        assert response.status_code == 200
        body = response.json()
        assert body["month"] == "2026-12"
        assert body["interim"] is True
        assert body["generated_at"].endswith("+03:00")
        assert body["file_path"] is None
        assert "# Отчёт о рабочем времени" in body["markdown"]

    def test_report_save_to_file(self, tmp_path):
        client, _app, _repo = make_client(tmp_path)
        response = client.post(
            "/api/v1/reports/monthly",
            json={"month": "2026-12", "save_to_file": True},
            headers=AUTH,
        )
        body = response.json()
        assert body["file_path"] is not None
        assert (tmp_path / "reports" / "work-time-2026-12.md").read_text(encoding="utf-8") == body["markdown"]

    def test_report_future_month_rejected(self, client):
        response = client.post(
            "/api/v1/reports/monthly", json={"month": "2027-01"}, headers=AUTH
        )
        assert response.status_code == 400
        assert envelope(response)["code"] == "REPORT_PERIOD_IN_FUTURE"

    def test_report_include_active_false(self, client):
        client.post("/api/v1/tracking/start", headers=AUTH)
        body = client.post(
            "/api/v1/reports/monthly",
            json={"month": "2026-12", "include_active": False},
            headers=AUTH,
        ).json()
        assert body["markdown"]


class TestPerimeter:
    def test_no_cors_headers(self, client):
        response = client.get(
            "/api/v1/intervals",
            headers={**AUTH, "Origin": "http://evil.example"},
        )
        assert response.status_code == 200
        assert "access-control-allow-origin" not in {key.lower() for key in response.headers}

    def test_foreign_host_rejected(self, client):
        response = client.get(
            "/api/v1/intervals", headers={**AUTH, "Host": "evil.example"}
        )
        assert response.status_code == 403
        assert envelope(response)["code"] == "INVALID_HOST"
