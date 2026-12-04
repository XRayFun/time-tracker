"""Зависимости API: контракт хранилища (SQLiteRepository) и хэш запроса.

Приложение строится над прикладными сервисами других агентов
(TrackingService, IntervalService, CalendarService, ReportService) и
SQLiteRepository из time_tracker.storage; протокол ниже фиксирует
минимальную поверхность хранилища, используемую API напрямую.
"""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Protocol

from time_tracker.domain.models import WorkInterval


class Repository(Protocol):
    """Минимальный контракт хранилища для уровня API."""

    def list_intervals(
        self,
        *,
        month: str | None = None,
        date_from: Any | None = None,
        date_to: Any | None = None,
        active: bool | None = None,
        include_deleted: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[WorkInterval], int]: ...

    def get_interval(self, interval_id: int) -> WorkInterval: ...

    def run_idempotent(
        self,
        key: str,
        request_hash: str,
        operation: Callable[[], tuple[int, dict[str, Any] | None]],
    ) -> tuple[int, dict[str, Any] | None, bool]: ...


def compute_request_hash(method: str, path: str, raw_body: bytes) -> str:
    """Хэш идемпотентности: method + path + тело запроса."""
    material = "\n".join([method, path, raw_body.decode("utf-8", errors="replace")])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()
