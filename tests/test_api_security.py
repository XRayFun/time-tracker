"""Тесты безопасности API (раздел 13 TZ)."""

from __future__ import annotations

import os
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from time_tracker.api import __main__ as api_main
from time_tracker.api import security
from time_tracker.api.app import create_app
from time_tracker.domain.time import MOSCOW_TZ, FrozenClock

TOKEN = "security-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW_TZ)


def make_client(tmp_path, token=TOKEN):
    clock = FrozenClock(NOW)
    app = create_app(repository=None, clock=clock, token=token, project_dir=tmp_path)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def client(tmp_path):
    return make_client(tmp_path)


@pytest.mark.security
class TestLoopbackPerimeter:
    def test_loopback_host_accepted(self, client):
        assert client.get("/api/v1/health").status_code == 200

    @pytest.mark.parametrize("host", ["192.168.1.100", "evil.example", "[::1]"])
    def test_non_loopback_host_rejected(self, client, host):
        response = client.get("/api/v1/intervals", headers={**AUTH, "Host": host})
        assert response.status_code == 403
        body = response.json()
        assert body["error"]["code"] == "INVALID_HOST"

    def test_docs_and_openapi_require_token(self, client):
        for path in ("/openapi.json", "/docs", "/redoc"):
            response = client.get(path)
            assert response.status_code == 401, path
        assert client.get("/openapi.json", headers=AUTH).status_code == 200

    def test_cross_origin_request_gets_no_data_headers(self, client):
        preflight = client.options(
            "/api/v1/intervals",
            headers={
                "Origin": "http://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        combined = {key.lower() for key in preflight.headers}
        assert "access-control-allow-origin" not in combined
        response = client.get(
            "/api/v1/intervals", headers={**AUTH, "Origin": "http://evil.example"}
        )
        assert "access-control-allow-origin" not in {key.lower() for key in response.headers}

    def test_uvicorn_binds_loopback_only(self, monkeypatch, tmp_path):
        captured = {}
        fake_app = object()

        def fake_run(app, **kwargs):
            captured["app"] = app
            captured.update(kwargs)

        monkeypatch.setattr("uvicorn.run", fake_run)
        monkeypatch.setattr("time_tracker.api.app.create_app", lambda **kw: fake_app)
        api_main.main(instance_name=f"Local\\time-tracker-test-{tmp_path.name}")
        assert captured["host"] == "127.0.0.1"
        assert captured["port"] == 8765


@pytest.mark.security
class TestTokenManagement:
    def test_explicit_token_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TIME_TRACKER_API_TOKEN", "env-token")
        assert security.resolve_token("explicit", tmp_path) == "explicit"

    def test_env_token_used(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TIME_TRACKER_API_TOKEN", "env-token")
        assert security.resolve_token(None, tmp_path) == "env-token"

    def test_token_file_created_atomically(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TIME_TRACKER_API_TOKEN", raising=False)
        token = security.resolve_token(None, tmp_path)
        assert token
        path = tmp_path / "data" / "api-token"
        assert path.read_text(encoding="utf-8").strip() == token
        assert security.resolve_token(None, tmp_path) == token
        leftovers = list((tmp_path / "data").glob("*.tmp*"))
        assert leftovers == []

    def test_env_token_overrides_file(self, tmp_path, monkeypatch):
        security.resolve_token(None, tmp_path)
        monkeypatch.setenv("TIME_TRACKER_API_TOKEN", "env-token")
        assert security.resolve_token(None, tmp_path) == "env-token"

    def test_audit_hmac_key_is_persistent_separate_and_env_aware(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TIME_TRACKER_AUDIT_KEY", raising=False)
        token = security.resolve_token(None, tmp_path)
        first = security.resolve_audit_key(None, tmp_path)
        second = security.resolve_audit_key(None, tmp_path)
        assert first == second
        assert len(first) == 32
        assert first.hex() != token
        assert (tmp_path / "data" / "audit-key").is_file()
        replacement = b"r" * 32
        monkeypatch.setenv("TIME_TRACKER_AUDIT_KEY", replacement.hex())
        assert security.resolve_audit_key(None, tmp_path) == replacement
        assert security.resolve_audit_key(b"e" * 32, tmp_path) == b"e" * 32

    def test_compare_digest_semantics(self):
        with pytest.raises(security.ApiError) as wrong:
            security.verify_bearer("Bearer nope", "secret")
        assert wrong.value.status_code == 401
        with pytest.raises(security.ApiError) as missing:
            security.verify_bearer(None, "secret")
        assert missing.value.status_code == 401
        security.verify_bearer("Bearer secret", "secret")

    def test_error_envelope_never_echoes_token(self, client):
        response = client.get(
            "/api/v1/intervals", headers={"Authorization": "Bearer leaked-value"}
        )
        assert "leaked-value" not in response.text
