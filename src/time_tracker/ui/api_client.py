"""HTTP-клиент REST API backend'а на stdlib urllib.

GUI обращается только к REST API (никогда к SQLite напрямую).
HTTP-слой не владеет виджетами и пригоден для юнит-тестов и CLI.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .i18n import tr
from ..storage.config import configured_api_url
from ..storage.identity import INSTALLATION_HEADER, read_installation_id

DEFAULT_BASE_URL = "http://127.0.0.1:8765/api/v1"
TOKEN_ENV = "TIME_TRACKER_API_TOKEN"
DEFAULT_TIMEOUT = 5.0
USER_AGENT = "time-tracker-ui/0.1"
_COMMENT_UNCHANGED = object()


class ApiClientError(Exception):
    """Ошибка вызова API с машиночитаемым кодом и HTTP-статусом."""

    def __init__(self, message: str, *, code: str = "UNKNOWN", status: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def resolve_token(
    token: str | None = None,
    *,
    token_file: str | Path | None = None,
) -> str | None:
    """Токен: явный аргумент, затем переменная окружения, затем data/api-token."""
    if token:
        return token.strip()
    env = os.environ.get(TOKEN_ENV)
    if env:
        return env.strip()
    path = Path(token_file) if token_file is not None else _default_token_file()
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _default_token_file() -> Path:
    try:
        from time_tracker.paths import data_dir

        return data_dir() / "api-token"
    except Exception:  # pragma: no cover - paths.py всегда доступен в проекте
        return Path("data/api-token")


class ApiClient:
    """Синхронный клиент локального REST API (вызывается из рабочих потоков)."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        token_file: str | Path | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        installation_id: str | None = None,
    ) -> None:
        self.base_url = (base_url or configured_api_url()).rstrip("/")
        self.timeout = timeout
        self.installation_id = (
            installation_id
            or read_installation_id(Path(token_file).parent / "installation-id" if token_file else _default_token_file().parent / "installation-id")
            or str(uuid.uuid4())
        )
        resolved = resolve_token(token, token_file=token_file)
        self.token: str | None = resolved
        self._token_file = token_file

    # ------------------------------------------------------------------ base

    def reload_token(self) -> None:
        self.token = resolve_token(None, token_file=self._token_file)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        headers[INSTALLATION_HEADER] = self.installation_id
        return headers

    def installation(self) -> dict[str, Any]:
        result = self.request("GET", "installation")
        return result if isinstance(result, dict) else {}

    def _url(self, path: str, params: dict[str, Any] | None = None) -> str:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url = f"{url}?{urllib.parse.urlencode(clean)}"
        return url

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any] | list[Any] | None:
        data = None
        headers = self._headers()
        if extra_headers:
            headers.update(extra_headers)
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._url(path, params), data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise self._error_from_response(exc) from exc
        except urllib.error.URLError as exc:
            raise ApiClientError(
                tr("Backend недоступен: {message}", message=exc.reason), code="BACKEND_UNAVAILABLE", status=0
            ) from exc
        except OSError as exc:
            raise ApiClientError(
                tr("Backend недоступен: {message}", message=exc), code="BACKEND_UNAVAILABLE", status=0
            ) from exc
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiClientError(
                tr("Некорректный ответ backend"), code="BAD_RESPONSE", status=200
            ) from exc

    def _error_from_response(self, exc: urllib.error.HTTPError) -> ApiClientError:
        status = exc.code
        code = "HTTP_ERROR"
        message = tr("Ошибка API (HTTP {code})", code=status)
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:
            body = None
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                code = str(error.get("code") or code)
                message = str(error.get("message") or message)
        if status == 401 and code == "HTTP_ERROR":
            code, message = "UNAUTHORIZED", tr("Неверный или отсутствующий токен")
        return ApiClientError(message, code=code, status=status)

    # --------------------------------------------------------------- health

    def health(self) -> dict[str, Any]:
        result = self.request("GET", "health")
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------- tracking

    def state(self) -> dict[str, Any]:
        result = self.request("GET", "tracking/state")
        return result if isinstance(result, dict) else {}

    def start(self, start_at: str | None = None) -> dict[str, Any]:
        body = {"start_at": start_at} if start_at else None
        result = self.request("POST", "tracking/start", json_body=body)
        return result if isinstance(result, dict) else {}

    def stop(self, end_at: str | None = None) -> dict[str, Any]:
        body = {"end_at": end_at} if end_at else None
        result = self.request("POST", "tracking/stop", json_body=body)
        return result if isinstance(result, dict) else {}

    def toggle(self) -> dict[str, Any]:
        result = self.request("POST", "tracking/toggle")
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------ intervals

    def list_intervals(
        self,
        *,
        month: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        active: bool | None = None,
        include_deleted: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "month": month,
            "from": from_date,
            "to": to_date,
            "active": active,
            "include_deleted": include_deleted,
            "limit": limit,
            "offset": offset,
        }
        result = self.request("GET", "intervals", params=params)
        return result if isinstance(result, dict) else {"items": [], "total": 0}

    def get_interval(self, interval_id: int) -> dict[str, Any]:
        result = self.request("GET", f"intervals/{interval_id}")
        return result if isinstance(result, dict) else {}

    def create_interval(
        self,
        start_at: str,
        end_at: str,
        *,
        comment: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"start_at": start_at, "end_at": end_at}
        if comment is not None:
            body["comment"] = comment
        extra_headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        result = self.request(
            "POST",
            "intervals",
            json_body=body,
            extra_headers=extra_headers,
        )
        return result if isinstance(result, dict) else {}

    def update_interval(
        self,
        interval_id: int,
        version: int,
        *,
        start_at: str | None = None,
        end_at: str | None = None,
        comment: str | None | object = _COMMENT_UNCHANGED,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"version": version}
        if start_at is not None:
            body["start_at"] = start_at
        if end_at is not None:
            body["end_at"] = end_at
        if comment is not _COMMENT_UNCHANGED:
            body["comment"] = comment
        extra_headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        result = self.request(
            "PATCH",
            f"intervals/{interval_id}",
            json_body=body,
            extra_headers=extra_headers,
        )
        return result if isinstance(result, dict) else {}

    def delete_interval(self, interval_id: int) -> None:
        self.request("DELETE", f"intervals/{interval_id}")

    def restore_interval(self, interval_id: int) -> dict[str, Any]:
        result = self.request("POST", f"intervals/{interval_id}/restore")
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------- calendar

    def calendar_days(self, month: str) -> list[dict[str, Any]]:
        result = self.request("GET", "calendar/days", params={"month": month})
        if isinstance(result, dict):
            result = result.get("days") or result.get("items") or []
        return result if isinstance(result, list) else []

    def calendar_day(self, date: str) -> dict[str, Any]:
        result = self.request("GET", f"calendar/days/{date}")
        return result if isinstance(result, dict) else {}

    def put_calendar_day(
        self,
        date: str,
        kind: str,
        norm_minutes: int,
        comment: str | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"kind": kind, "norm_minutes": int(norm_minutes)}
        if comment:
            body["comment"] = comment
        extra_headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        result = self.request(
            "PUT",
            f"calendar/days/{date}",
            json_body=body,
            extra_headers=extra_headers,
        )
        return result if isinstance(result, dict) else {}

    def delete_calendar_day(self, date: str) -> None:
        self.request("DELETE", f"calendar/days/{date}")

    def transfer_workday(
        self, source_date: str, target_date: str, comment: str | None = None
    ) -> dict[str, Any]:
        """Атомарный перенос рабочего дня — один POST /calendar/transfer."""
        body: dict[str, Any] = {"source_date": source_date, "target_date": target_date}
        if comment:
            body["comment"] = comment
        result = self.request("POST", "calendar/transfer", json_body=body)
        return result if isinstance(result, dict) else {}

    # ---------------------------------------------------------------- audit

    def audit_events(
        self, *, limit: int = 100, offset: int = 0, before_id: int | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if before_id is not None:
            params["before_id"] = before_id
        result = self.request("GET", "audit/events", params=params)
        return result if isinstance(result, dict) else {"items": [], "total": 0}

    def audit_integrity(self) -> dict[str, Any]:
        result = self.request("GET", "audit/integrity")
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------- calendar

    def get_default_settings(self) -> dict[str, Any]:
        """GET /settings/defaults: {version, updated_at, schedule{...}}."""
        result = self.request("GET", "settings/defaults")
        return result if isinstance(result, dict) else {}

    def put_default_settings(
        self,
        schedule: dict[str, Any],
        version: int,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """PUT /settings/defaults: {version, schedule}; конфликт версии — 409."""
        body: dict[str, Any] = {"version": int(version), "schedule": schedule}
        extra_headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        result = self.request(
            "PUT", "settings/defaults", json_body=body, extra_headers=extra_headers
        )
        return result if isinstance(result, dict) else {}

    # --------------------------------------------------------------- report

    def monthly_report(
        self,
        month: str,
        *,
        include_active: bool = True,
        save_to_file: bool = False,
    ) -> dict[str, Any]:
        result = self.request(
            "POST",
            "reports/monthly",
            json_body={
                "month": month,
                "include_active": include_active,
                "save_to_file": save_to_file,
            },
        )
        return result if isinstance(result, dict) else {}
