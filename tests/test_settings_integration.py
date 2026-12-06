from __future__ import annotations

from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from time_tracker.api.app import create_app
from time_tracker.domain.settings import DefaultSchedule
from time_tracker.domain.time import FrozenClock, parse_moscow_datetime
from time_tracker.storage.repository import SQLiteRepository

TOKEN = "settings-acceptance-token"
HEADERS = {"Host": "127.0.0.1", "Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def app_env(tmp_path):
    clock = FrozenClock(parse_moscow_datetime("2026-12-04T12:00:00+03:00"))
    repository = SQLiteRepository(tmp_path / "settings.db", now=clock.now)
    repository.initialize()
    app = create_app(repository=repository, clock=clock, token=TOKEN, project_dir=tmp_path)
    try:
        yield app, repository
    finally:
        repository.close()


def auth_headers() -> dict[str, str]:
    return dict(HEADERS)


@pytest.mark.integration
def test_profile_revision_affects_next_norm_query_without_restarting(app_env):
    app, _repository = app_env
    with TestClient(app) as client:
        assert client.get("/api/v1/settings/defaults", headers={"Host": "127.0.0.1"}).status_code == 401
        response = client.get("/api/v1/settings/defaults", headers=auth_headers())
        assert response.status_code == 200
        original = response.json()
        assert original["version"] == 1
        state = client.get("/api/v1/tracking/state", headers=auth_headers()).json()
        assert state["today"]["norm_seconds"] == 405 * 60

        edited = original["schedule"]
        edited["days"][4]["norm_minutes"] = 400
        body = {"version": original["version"], "schedule": edited}
        update = client.put(
            "/api/v1/settings/defaults",
            headers={**auth_headers(), "Idempotency-Key": "acceptance-profile-v2"},
            json=body,
        )
        assert update.status_code == 200, update.text
        saved = update.json()
        assert saved["version"] == 2

        replay = client.put(
            "/api/v1/settings/defaults",
            headers={**auth_headers(), "Idempotency-Key": "acceptance-profile-v2"},
            json=body,
        )
        assert replay.status_code == 200
        assert replay.json() == saved

        state = client.get("/api/v1/tracking/state", headers=auth_headers()).json()
        assert state["today"]["norm_seconds"] == 400 * 60
        friday = client.get("/api/v1/calendar/days/2026-12-04", headers=auth_headers()).json()
        assert friday["norm_minutes"] == 400
        assert friday["source"] == "TEMPLATE"

        conflict = client.put(
            "/api/v1/settings/defaults",
            headers=auth_headers(),
            json={"version": original["version"], "schedule": edited},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "SETTINGS_VERSION_CONFLICT"
        current = client.get("/api/v1/settings/defaults", headers=auth_headers()).json()
        assert current["version"] == 2
        assert current["schedule"]["days"][4]["norm_minutes"] == 400

        schema = client.get("/openapi.json", headers=auth_headers()).json()
        operation = schema["paths"]["/api/v1/settings/defaults"]["put"]
        assert operation["security"] == [{"LocalBearer": []}]


@pytest.mark.integration
def test_invalid_profile_does_not_clobber_saved_defaults(app_env):
    app, _repository = app_env
    with TestClient(app) as client:
        original = client.get("/api/v1/settings/defaults", headers=auth_headers()).json()
        edited = deepcopy(original["schedule"])
        edited["lunch_end"] = "11:00:00"
        response = client.put(
            "/api/v1/settings/defaults",
            headers=auth_headers(),
            json={"version": original["version"], "schedule": edited},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] in {"INVALID_LUNCH_TIME", "VALIDATION_ERROR"}
        current = client.get("/api/v1/settings/defaults", headers=auth_headers()).json()
        assert current == original


@pytest.mark.integration
def test_profile_change_does_not_rewrite_interval_or_date_override(app_env):
    app, _repository = app_env
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/intervals",
            headers=auth_headers(),
            json={"start_at": "2026-12-01T09:00:00+03:00", "end_at": "2026-12-01T18:00:00+03:00"},
        )
        assert created.status_code == 201
        interval_id = created.json()["id"]
        override = client.put(
            "/api/v1/calendar/days/2026-12-04",
            headers=auth_headers(),
            json={"kind": "DAY_OFF", "norm_minutes": 0},
        )
        assert override.status_code == 200

        profile = client.get("/api/v1/settings/defaults", headers=auth_headers()).json()
        profile["schedule"]["days"][4] = {"weekday": 4, "kind": "WORKDAY", "norm_minutes": 420}
        updated = client.put(
            "/api/v1/settings/defaults",
            headers=auth_headers(),
            json={"version": profile["version"], "schedule": profile["schedule"]},
        )
        assert updated.status_code == 200
        interval = client.get(f"/api/v1/intervals/{interval_id}", headers=auth_headers()).json()
        assert interval["start_at"] == "2026-12-01T09:00:00+03:00"
        assert interval["end_at"] == "2026-12-01T18:00:00+03:00"
        assert interval["duration_seconds"] == 9 * 3600

        friday = client.get("/api/v1/calendar/days/2026-12-04", headers=auth_headers()).json()
        assert friday["norm_minutes"] == 0
        assert friday["source"] == "OVERRIDE"
        assert DefaultSchedule.from_dict(updated.json()["schedule"]).days[4].norm_minutes == 420
