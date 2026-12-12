"""Pydantic-схемы REST API."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, StringConstraints
from time_tracker.domain.models import INTERVAL_COMMENT_MAX_LENGTH
from time_tracker.domain.time import MOSCOW_OFFSET, MOSCOW_TZ


def _require_moscow(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Время должно содержать явное смещение +03:00")
    if value.utcoffset() != MOSCOW_OFFSET:
        raise ValueError("Поддерживается только московское смещение +03:00")
    return value.astimezone(MOSCOW_TZ).replace(microsecond=0)


MoscowDateTime = Annotated[datetime, AfterValidator(_require_moscow)]
IntervalComment = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=INTERVAL_COMMENT_MAX_LENGTH),
]


class HealthOut(BaseModel):
    status: str
    version: str
    timezone: str
    database_backend: str | None = None


class IntervalOut(BaseModel):
    id: int
    start_at: datetime
    end_at: datetime | None
    duration_seconds: int
    active: bool
    version: int
    deleted_at: datetime | None
    comment: str | None


class IntervalListOut(BaseModel):
    items: list[IntervalOut]
    total: int
    limit: int
    offset: int


class TodayOut(BaseModel):
    date: date
    worked_seconds: int
    norm_seconds: int
    overtime_seconds: int
    shortfall_seconds: int


class TrackingStateOut(BaseModel):
    active: bool
    active_interval: IntervalOut | None
    today: TodayOut


class StartBody(BaseModel):
    start_at: MoscowDateTime | None = None


class StopBody(BaseModel):
    end_at: MoscowDateTime | None = None


class ToggleBody(BaseModel):
    start_at: MoscowDateTime | None = None
    end_at: MoscowDateTime | None = None


class ToggleOut(BaseModel):
    action: Literal["started", "stopped"]
    interval: IntervalOut


class IntervalCreateBody(BaseModel):
    start_at: MoscowDateTime
    end_at: MoscowDateTime
    comment: IntervalComment | None = None


class IntervalPatchBody(BaseModel):
    version: int
    start_at: MoscowDateTime | None = None
    end_at: MoscowDateTime | None = None
    comment: IntervalComment | None = None


class AuditIntegrityOut(BaseModel):
    valid: bool
    checked_events: int
    last_event_id: int | None
    last_hash: str | None
    broken_event_id: int | None
    error: str | None


class AuditEventOut(BaseModel):
    event_id: int
    occurred_at: datetime
    actor: str
    user_agent: str | None
    method: str
    action: str
    path: str
    entity_type: str
    entity_id: str | None
    request: Any | None
    response_status: int
    response: Any | None
    outcome: Literal["SUCCESS", "REPLAYED", "ERROR"]
    error_code: str | None
    idempotency_key_hash: str | None
    request_hash: str
    previous_hash: str
    entry_hash: str
    installation_id: str | None = None


class AuditListOut(BaseModel):
    items: list[AuditEventOut]
    total: int
    limit: int
    offset: int


class CalendarDayOut(BaseModel):
    date: date
    weekday: int
    kind: str
    norm_minutes: int
    comment: str | None
    source: str


class CalendarMonthOut(BaseModel):
    month: str
    days: list[CalendarDayOut]


class CalendarPutBody(BaseModel):
    kind: Literal["WORKDAY", "DAY_OFF"]
    norm_minutes: int = 0
    comment: str | None = None


class CalendarTransferBody(BaseModel):
    source_date: date
    target_date: date
    comment: str | None = None


class CalendarTransferOut(BaseModel):
    source: CalendarDayOut
    target: CalendarDayOut


class ReportRequest(BaseModel):
    month: str
    include_active: bool = True
    save_to_file: bool = False


class ReportOut(BaseModel):
    month: str
    generated_at: datetime
    markdown: str
    file_path: str | None
    interim: bool
