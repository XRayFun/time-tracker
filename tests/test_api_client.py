"""Тесты HTTP-клиента API (stdlib) — фейковый HTTP-сервер, без реального backend."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from time_tracker.ui.api_client import ApiClient, ApiClientError


@pytest.fixture()
def fake_backend():
    """Минимальный HTTP-сервер, отвечающий по маршруту и проверяющий заголовки."""
    routes: dict[tuple[str, str], object] = {}
    seen: dict[str, object] = {}

    class Handler(BaseHTTPRequestHandler):
        def _respond(self, status: int, body: object) -> None:
            raw = json.dumps(body).encode("utf-8") if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            seen["method"] = self.command
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization")
            seen["idempotency_key"] = self.headers.get("Idempotency-Key")
            seen["body"] = json.loads(body) if body else None
            key = (self.command, self.path.split("?")[0].removeprefix("/api/v1"))
            if key in routes:
                status, payload = routes[key]
                self._respond(status, payload)
                return
            self._respond(
                404,
                {"error": {"code": "NOT_FOUND", "message": "Не найдено"}},
            )

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

        def log_message(self, *args) -> None:  # тишина в выводе тестов
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield routes, seen, f"http://127.0.0.1:{server.server_port}/api/v1"
    server.shutdown()


def make_client(base_url: str) -> ApiClient:
    return ApiClient(base_url, token="secret-token", timeout=3)


def test_health_and_bearer_header(fake_backend):
    routes, seen, base = fake_backend
    routes[("GET", "/health")] = 200, {"status": "ok", "version": "0.1.0"}
    client = make_client(base)
    result = client.health()
    assert result["status"] == "ok"
    assert seen["auth"] == "Bearer secret-token"


def test_state_and_toggle(fake_backend):
    routes, seen, base = fake_backend
    routes[("GET", "/tracking/state")] = 200, {"active_interval": None}
    routes[("POST", "/tracking/toggle")] = 200, {"active_interval": {"id": 1}}
    client = make_client(base)
    assert client.state()["active_interval"] is None
    assert client.toggle()["active_interval"]["id"] == 1
    assert seen["method"] == "POST"


def test_start_stop_explicit(fake_backend):
    routes, seen, base = fake_backend
    routes[("POST", "/tracking/start")] = 201, {"id": 7}
    routes[("POST", "/tracking/stop")] = 200, {"id": 7}
    client = make_client(base)
    assert client.start()["id"] == 7
    assert seen["body"] is None
    assert client.stop()["id"] == 7


def test_list_intervals_with_filters(fake_backend):
    routes, seen, base = fake_backend
    routes[("GET", "/intervals")] = 200, {"items": [], "total": 0}
    client = make_client(base)
    client.list_intervals(month="2026-12", active=False, include_deleted=True, limit=50)
    assert "month=2026-12" in seen["path"]
    assert "active=False" in seen["path"]
    assert "limit=50" in seen["path"]


def test_create_update_delete_restore(fake_backend):
    routes, seen, base = fake_backend
    routes[("POST", "/intervals")] = 201, {"id": 42, "version": 1}
    routes[("PATCH", "/intervals/42")] = 200, {"id": 42, "version": 2}
    routes[("DELETE", "/intervals/42")] = 204, None
    routes[("POST", "/intervals/42/restore")] = 200, {"id": 42, "version": 3}
    client = make_client(base)

    created = client.create_interval("2026-12-03T09:00:00+03:00", "2026-12-03T12:00:00+03:00")
    assert created["id"] == 42
    assert seen["body"]["start_at"].endswith("+03:00")

    client.update_interval(42, 1, end_at="2026-12-03T13:00:00+03:00")
    assert seen["body"] == {"version": 1, "end_at": "2026-12-03T13:00:00+03:00"}

    assert client.delete_interval(42) is None
    assert client.restore_interval(42)["version"] == 3


def test_interval_comments_and_patch_omission(fake_backend):
    routes, seen, base = fake_backend
    routes[("POST", "/intervals")] = 201, {"id": 42, "version": 1}
    routes[("PATCH", "/intervals/42")] = 200, {"id": 42, "version": 2}
    client = make_client(base)

    client.create_interval(
        "2026-12-03T09:00:00+03:00",
        "2026-12-03T12:00:00+03:00",
        comment="Разработка",
    )
    assert seen["body"]["comment"] == "Разработка"

    client.update_interval(42, 1, comment="Уточнение")
    assert seen["body"] == {"version": 1, "comment": "Уточнение"}
    client.update_interval(42, 2, comment=None)
    assert seen["body"] == {"version": 2, "comment": None}
    client.update_interval(42, 3, end_at="2026-12-03T13:00:00+03:00")
    assert seen["body"] == {"version": 3, "end_at": "2026-12-03T13:00:00+03:00"}


def test_create_interval_can_send_idempotency_key(fake_backend):
    routes, seen, base = fake_backend
    routes[("POST", "/intervals")] = 201, {"id": 42, "version": 1}
    client = make_client(base)
    client.create_interval(
        "2026-12-03T09:00:00+03:00",
        "2026-12-03T10:00:00+03:00",
        idempotency_key="sheets-2026-04-test",
    )
    assert seen["idempotency_key"] == "sheets-2026-04-test"

    routes[("PATCH", "/intervals/42")] = 200, {"id": 42, "version": 2}
    client.update_interval(
        42,
        2,
        end_at="2026-12-03T13:00:00+03:00",
        idempotency_key="sheets-lunch-split-test",
    )
    assert seen["idempotency_key"] == "sheets-lunch-split-test"

    routes[("PUT", "/calendar/days/2026-06-12")] = 200, {"date": "2026-06-12"}
    client.put_calendar_day(
        "2026-06-12",
        "DAY_OFF",
        0,
        "Выходной",
        idempotency_key="sheets-day-off-test",
    )
    assert seen["idempotency_key"] == "sheets-day-off-test"


def test_audit_read_methods(fake_backend):
    routes, seen, base = fake_backend
    routes[("GET", "/audit/events")] = 200, {"items": [], "total": 0}
    routes[("GET", "/audit/integrity")] = 200, {"valid": True, "checked_events": 0}
    client = make_client(base)
    assert client.audit_events(limit=50, offset=10)["total"] == 0
    assert "limit=50" in seen["path"] and "offset=10" in seen["path"]
    client.audit_events(limit=500, before_id=201)
    assert "before_id=201" in seen["path"]
    assert "limit=500" in seen["path"]
    assert client.audit_integrity()["valid"] is True
    assert seen["path"] == "/api/v1/audit/integrity"


def test_calendar_methods(fake_backend):
    routes, seen, base = fake_backend
    routes[("GET", "/calendar/days")] = 200, {"days": [{"date": "2026-12-12", "kind": "WORKDAY"}]}
    routes[("PUT", "/calendar/days/2026-12-12")] = 200, {"date": "2026-12-12"}
    routes[("DELETE", "/calendar/days/2026-12-12")] = 204, None
    client = make_client(base)

    days = client.calendar_days("2026-12")
    assert days[0]["kind"] == "WORKDAY"
    client.put_calendar_day("2026-12-12", "WORKDAY", 480, "Рабочая суббота")
    assert seen["body"] == {"kind": "WORKDAY", "norm_minutes": 480, "comment": "Рабочая суббота"}
    client.delete_calendar_day("2026-12-12")
    assert seen["method"] == "DELETE"


def test_monthly_report_defaults(fake_backend):
    routes, seen, base = fake_backend
    routes[("POST", "/reports/monthly")] = 200, {"month": "2026-12", "markdown": "# Отчёт"}
    client = make_client(base)
    result = client.monthly_report("2026-12", save_to_file=True)
    assert result["markdown"].startswith("# Отчёт")
    assert seen["body"] == {"month": "2026-12", "include_active": True, "save_to_file": True}


def test_error_parsing_russian_message(fake_backend):
    routes, _, base = fake_backend
    routes[("POST", "/tracking/start")] = (
        409,
        {"error": {"code": "ACTIVE_INTERVAL_EXISTS", "message": "Уже есть активный интервал"}},
    )
    client = make_client(base)
    with pytest.raises(ApiClientError) as exc_info:
        client.start()
    assert exc_info.value.code == "ACTIVE_INTERVAL_EXISTS"
    assert exc_info.value.status == 409
    assert "активный интервал" in exc_info.value.message


def test_unauthorized_without_token(fake_backend):
    routes, _, base = fake_backend
    routes[("GET", "/tracking/state")] = (
        401,
        {"error": {"code": "UNAUTHORIZED", "message": "Требуется токен"}},
    )
    client = ApiClient(base, token="wrong")
    with pytest.raises(ApiClientError) as exc_info:
        client.state()
    assert exc_info.value.status == 401


def test_backend_unavailable():
    client = ApiClient("http://127.0.0.1:1/api/v1", token="t", timeout=1)
    with pytest.raises(ApiClientError) as exc_info:
        client.health()
    assert exc_info.value.code == "BACKEND_UNAVAILABLE"


def test_transfer_workday_single_request(fake_backend):
    routes, seen, base = fake_backend
    routes[("POST", "/calendar/transfer")] = 200, {
        "source": {"date": "2026-12-07", "kind": "DAY_OFF"},
        "target": {"date": "2026-12-12", "kind": "WORKDAY", "norm_minutes": 480},
    }
    client = make_client(base)
    result = client.transfer_workday("2026-12-07", "2026-12-12", "Рабочая суббота")
    assert result["target"]["norm_minutes"] == 480
    assert seen["method"] == "POST"
    assert seen["path"].endswith("/calendar/transfer")
    assert seen["body"] == {
        "source_date": "2026-12-07",
        "target_date": "2026-12-12",
        "comment": "Рабочая суббота",
    }


def test_transfer_workday_without_comment(fake_backend):
    routes, seen, base = fake_backend
    routes[("POST", "/calendar/transfer")] = 200, {}
    client = make_client(base)
    client.transfer_workday("2026-12-07", "2026-12-12")
    assert seen["body"] == {"source_date": "2026-12-07", "target_date": "2026-12-12"}


def test_token_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TIME_TRACKER_API_TOKEN", "env-token")
    client = ApiClient("http://127.0.0.1:1/api/v1")
    assert client.token == "env-token"


def test_token_from_file(monkeypatch, tmp_path):
    monkeypatch.delenv("TIME_TRACKER_API_TOKEN", raising=False)
    token_file = tmp_path / "api-token"
    token_file.write_text("file-token\n", encoding="utf-8")
    client = ApiClient("http://127.0.0.1:1/api/v1", token_file=token_file)
    assert client.token == "file-token"
