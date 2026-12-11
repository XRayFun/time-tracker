"""Централизованная обвязка аудита изменяющих HTTP-запросов."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from fastapi import Request

from ..domain.errors import TimeTrackerError
from ..storage.audit import AuditInput, AuditTrail
from .errors import ApiError

logger = logging.getLogger("time_tracker.api")
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_current_request: ContextVar[Request | None] = ContextVar("time_tracker_audit_request", default=None)


@contextmanager
def request_audit_context(request: Request) -> Iterator[None]:
    token = _current_request.set(request)
    try:
        yield
    finally:
        _current_request.reset(token)


def _meta(request: Request) -> dict[str, Any]:
    route = request.scope.get("route")
    route_path = getattr(route, "path", request.url.path)
    query = request.url.query
    path = request.url.path + (f"?{query}" if query else "")
    parts = [part for part in route_path.removeprefix("/api/v1/").split("/") if part]
    user_agent = request.headers.get("user-agent")
    return {
        "actor": "ui" if (user_agent or "").startswith("time-tracker-ui/") else "external_api",
        "user_agent": user_agent,
        "method": request.method,
        "action": f"{request.method} {route_path}",
        "path": path,
        "entity_type": parts[0] if parts else "unknown",
        "entity_id": ",".join(f"{key}={value}" for key, value in sorted(request.path_params.items())) or None,
    }


def _error_details(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, (TimeTrackerError, ApiError)):
        return int(exc.status_code), exc.code
    return 500, "INTERNAL_ERROR"


class RequestAudit:
    """Единая точка аудита/idempotency для всех существующих и будущих мутаций."""

    def __init__(self, repository: Any, trail: AuditTrail) -> None:
        self._repo = repository
        self.trail = trail

    @staticmethod
    def capture_body(request: Request, raw_body: bytes) -> None:
        """Сохраняет структуру JSON; не-JSON заменяет digest'ом, не сырым текстом."""
        if not raw_body:
            request.state.audit_request_data = None
            return
        try:
            request.state.audit_request_data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            request.state.audit_request_data = {
                "unparsed": True,
                "size_bytes": len(raw_body),
                "sha256": hashlib.sha256(raw_body).hexdigest(),
            }

    def run(
        self,
        key: str | None,
        request_hash: str,
        operation: Callable[[], tuple[int, dict[str, Any]]],
    ) -> tuple[int, dict[str, Any]]:
        request = _current_request.get()
        if request is None:
            raise RuntimeError("API-мутация вызвана вне HTTP-контекста аудита")

        def audited_operation() -> tuple[int, dict[str, Any]]:
            # Внешний with обязателен и без Idempotency-Key: transaction сервиса
            # становится вложенной и не коммитится до записи аудита.
            with self._repo.write_transaction():
                status, body = operation()
                self._record(
                    request,
                    key=key,
                    request_hash=request_hash,
                    status=status,
                    body=body,
                    outcome="SUCCESS",
                )
            # Только после успешного COMMIT: иначе сбой COMMIT подавил бы ERROR.
            request.state.audit_logged = True
            return status, body

        try:
            if key:
                status, body, replayed = self._repo.run_idempotent(
                    key, request_hash, audited_operation
                )
                body = body or {}
            else:
                status, body = audited_operation()
                replayed = False
            if replayed:
                with self._repo.write_transaction():
                    self._record(
                        request,
                        key=key,
                        request_hash=request_hash,
                        status=status,
                        body=body,
                        outcome="REPLAYED",
                    )
                request.state.audit_logged = True
            return status, body
        except Exception as exc:
            status, code = _error_details(exc)
            try:
                self.record_http_error(request, status, code)
            except Exception:
                # Первичная ошибка не должна быть заменена вторичной ошибкой
                # записи отказа. Исходная успешная мутация уже откачена выше.
                logger.exception("Не удалось записать отказ в журнал аудита")
            raise

    def record_http_error(self, request: Request, status: int, code: str) -> None:
        """Записать отказ вне транзакции данных (включая 401/403/422 до endpoint)."""
        if request.method not in MUTATING_METHODS or status < 400:
            return
        if getattr(request.state, "audit_logged", False):
            return
        with self._repo.write_transaction():
            self._record(
                request,
                key=getattr(request.state, "audit_idempotency_key", None),
                request_hash=getattr(request.state, "audit_request_hash", "unavailable"),
                status=status,
                body={"error": {"code": code}},
                outcome="ERROR",
                error_code=code,
            )
        request.state.audit_logged = True

    def _record(
        self,
        request: Request,
        *,
        key: str | None,
        request_hash: str,
        status: int,
        body: Any,
        outcome: str,
        error_code: str | None = None,
    ) -> None:
        self.trail.append(
            AuditInput(
                **_meta(request),
                request_data=getattr(request.state, "audit_request_data", None),
                response_status=status,
                response_data=body,
                outcome=outcome,
                request_hash=request_hash,
                idempotency_key=key,
                error_code=error_code,
            )
        )
