"""Append-only аудит API с HMAC-SHA256 цепочкой записей."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from ..domain.time import format_moscow
from .identity import request_installation_id

GENESIS_HASH = "0" * 64
MAX_STORED_PAYLOAD = 12_000
_SENSITIVE_KEY_PARTS = ("authorization", "password", "token", "secret", "api_key", "apikey")
_BEARER_RE = re.compile(r"(?i)bearer\s+[^\s,;]+")


@dataclass(frozen=True, slots=True)
class AuditInput:
    """Входные данные события; секретные HTTP-заголовки здесь отсутствуют by design."""

    actor: str
    user_agent: str | None
    method: str
    action: str
    path: str
    entity_type: str
    entity_id: str | None
    request_data: Any
    response_status: int
    response_data: Any
    outcome: str
    request_hash: str
    idempotency_key: str | None = None
    error_code: str | None = None
    installation_id: str | None = None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            lowered = name.lower()
            if any(part in lowered for part in _SENSITIVE_KEY_PARTS):
                result[name] = "<redacted>"
            else:
                result[name] = _sanitize(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return _BEARER_RE.sub("Bearer <redacted>", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _payload_json(value: Any) -> str:
    encoded = _json(_sanitize(value))
    if len(encoded.encode("utf-8")) <= MAX_STORED_PAYLOAD:
        return encoded
    return _json({"truncated": True, "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()})


def _event_hash(event: dict[str, Any], key: bytes) -> str:
    """Подписывает все поля строки, кроме самой подписи, canonical JSON."""
    return hmac.new(key, _json(event).encode("utf-8"), hashlib.sha256).hexdigest()


class AuditTrail:
    """Потокобезопасный журнал поверх соединения и блокировки репозитория.

    append() вызывается внутри write_transaction: бизнес-запись, аудит и
    idempotency-key фиксируются или откатываются вместе. HMAC-секрет хранится
    отдельно от БД. Внешний журнал последнего (id, hash) можно вести по
    read-only /audit/integrity для обнаружения отката всей БД или хвоста.
    """

    def __init__(
        self,
        repository: Any,
        *,
        key: bytes,
        now: Callable[[], datetime],
    ) -> None:
        if len(key) < 32:
            raise ValueError("Ключ аудита должен содержать не менее 32 байт")
        self._repo = repository
        self._key = key
        self._now = now

    @property
    def _connection(self) -> sqlite3.Connection:
        return self._repo._connection

    def _last_row(self) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM audit_events ORDER BY event_id DESC LIMIT 1"
        ).fetchone()

    @staticmethod
    def _signed_fields(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        result = {
            "event_id": row["event_id"],
            "occurred_at": row["occurred_at"],
            "actor": row["actor"],
            "user_agent": row["user_agent"],
            "method": row["method"],
            "action": row["action"],
            "path": row["path"],
            "entity_type": row["entity_type"],
            "entity_id": row["entity_id"],
            "request_json": row["request_json"],
            "response_status": row["response_status"],
            "response_json": row["response_json"],
            "outcome": row["outcome"],
            "error_code": row["error_code"],
            "idempotency_key_hash": row["idempotency_key_hash"],
            "request_hash": row["request_hash"],
            "previous_hash": row["previous_hash"],
        }
        installation_id = (
            row["installation_id"]
            if "installation_id" in row.keys()
            else row.get("installation_id") if isinstance(row, dict) else None
        )
        if installation_id is not None:
            result["installation_id"] = installation_id
        return result

    def append(self, event: AuditInput) -> int:
        """Добавить событие в текущей транзакции; UPDATE/DELETE запрещены триггерами."""
        with self._repo._lock:
            last = self._last_row()
            if last is None:
                next_id, previous_hash = 1, GENESIS_HASH
            else:
                next_id = int(last["event_id"]) + 1
                previous_hash = last["entry_hash"]
            values = {
                "event_id": next_id,
                "occurred_at": format_moscow(self._now()),
                "actor": event.actor,
                "user_agent": (event.user_agent or "")[:300] or None,
                "method": event.method,
                "action": event.action,
                "path": event.path[:2000],
                "entity_type": event.entity_type,
                "entity_id": event.entity_id,
                "request_json": _payload_json(event.request_data),
                "response_status": int(event.response_status),
                "response_json": _payload_json(event.response_data),
                "outcome": event.outcome,
                "error_code": event.error_code,
                "idempotency_key_hash": (
                    hashlib.sha256(event.idempotency_key.encode("utf-8")).hexdigest()
                    if event.idempotency_key
                    else None
                ),
                "request_hash": event.request_hash,
                "previous_hash": previous_hash,
                "installation_id": (
                    event.installation_id
                    or request_installation_id()
                    or getattr(self._repo, "current_installation_id", lambda: None)()
                ),
            }
            entry_hash = _event_hash(values, self._key)
            self._connection.execute(
                "INSERT INTO audit_events ("
                "event_id, occurred_at, actor, user_agent, method, action, path, "
                "entity_type, entity_id, request_json, response_status, response_json, "
                "outcome, error_code, idempotency_key_hash, request_hash, previous_hash, installation_id, entry_hash"
                ") VALUES ("
                ":event_id, :occurred_at, :actor, :user_agent, :method, :action, :path, "
                ":entity_type, :entity_id, :request_json, :response_status, :response_json, "
                ":outcome, :error_code, :idempotency_key_hash, :request_hash, :previous_hash, :installation_id, :entry_hash"
                ")",
                {**values, "entry_hash": entry_hash},
            )
            return next_id

    @staticmethod
    def _public_event(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["request"] = json.loads(result.pop("request_json")) if result.get("request_json") else None
        result["response"] = json.loads(result.pop("response_json")) if result.get("response_json") else None
        return result

    def list_events(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        before_id: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Общий журнал владельца, newest→oldest; before_id — стабильный курсор.

        Доступ ко всем записям намеренно общий для Bearer-владельца, не tenant.
        UUID в событии описывает источник операции для расследования, а не ACL.
        """
        with self._repo._lock:
            where = "WHERE event_id < ?" if before_id is not None else ""
            where_params: tuple[int, ...] = (before_id,) if before_id is not None else ()
            total = int(
                self._connection.execute(
                    f"SELECT COUNT(*) FROM audit_events {where}", where_params
                ).fetchone()[0]
            )
            rows = self._connection.execute(
                f"SELECT * FROM audit_events {where} "
                "ORDER BY event_id DESC LIMIT ? OFFSET ?",
                (*where_params, limit, offset),
            ).fetchall()
            return [self._public_event(row) for row in rows], total

    def verify(self) -> dict[str, Any]:
        """Пересчитать HMAC всех записей и связи previous_hash."""
        with self._repo._lock:
            rows = self._connection.execute("SELECT * FROM audit_events ORDER BY event_id").fetchall()
            previous = GENESIS_HASH
            for row in rows:
                event_id = int(row["event_id"])
                if row["previous_hash"] != previous:
                    return self._invalid(rows, event_id, "Нарушена связь previous_hash")
                expected_hash = _event_hash(self._signed_fields(row), self._key)
                if not hmac.compare_digest(expected_hash, row["entry_hash"]):
                    return self._invalid(rows, event_id, "Не совпал HMAC записи")
                previous = row["entry_hash"]
            return {
                "valid": True,
                "checked_events": len(rows),
                "last_event_id": int(rows[-1]["event_id"]) if rows else None,
                "last_hash": previous if rows else None,
                "broken_event_id": None,
                "error": None,
            }

    @staticmethod
    def _invalid(rows: list[sqlite3.Row], event_id: int | None, error: str) -> dict[str, Any]:
        return {
            "valid": False,
            "checked_events": len(rows),
            "last_event_id": int(rows[-1]["event_id"]) if rows else None,
            "last_hash": rows[-1]["entry_hash"] if rows else None,
            "broken_event_id": event_id,
            "error": error,
        }
