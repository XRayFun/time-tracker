"""FastAPI-приложение локального REST API time-tracker (разделы 12–13 TZ).

Уровень API не содержит бизнес-арифметики: он валидирует протокол и
делегирует прикладным сервисам (TrackingService, IntervalService,
CalendarService, ReportService) над SQLiteRepository.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.openapi.utils import get_openapi
from starlette.exceptions import HTTPException as StarletteHTTPException
from time_tracker import __version__
from time_tracker.application.calendar import CalendarService
from time_tracker.application.intervals import IntervalService
from time_tracker.application.reporting import ReportService
from time_tracker.application.tracking import TrackingService
from time_tracker.domain.errors import (
    BadRequestError,
    ConflictError,
    TimeTrackerError,
    ValidationError,
)
from time_tracker.domain.schedule import WorkSchedule
from time_tracker.domain.settings import DefaultSchedule
from time_tracker.domain.time import Clock, SystemClock, moscow_now
from time_tracker.paths import project_root
from time_tracker.storage.audit import AuditTrail
from time_tracker.storage.backups import BackupManager
from time_tracker.storage.config import POSTGRESQL, SQLITE, load_connection
from time_tracker.storage.identity import (
    INSTALLATION_HEADER,
    installation_context,
    request_installation_id,
    validate_installation_id,
)
from time_tracker.storage.repository import SQLiteRepository

from . import errors as api_errors
from .audit import RequestAudit, request_audit_context
from .dependencies import compute_request_hash
from .settings_schemas import (
    DefaultSettingsEnvelopeOut,
    SettingsPutBody,
)
from .schemas import (
    AuditIntegrityOut,
    AuditListOut,
    CalendarDayOut,
    CalendarMonthOut,
    CalendarPutBody,
    CalendarTransferBody,
    CalendarTransferOut,
    HealthOut,
    IntervalCreateBody,
    IntervalListOut,
    IntervalOut,
    IntervalPatchBody,
    ReportOut,
    ReportRequest,
    StartBody,
    StopBody,
    ToggleBody,
    ToggleOut,
    TrackingStateOut,
)
from .security import resolve_audit_key, resolve_token, verify_bearer

logger = logging.getLogger("time_tracker.api")

API_PREFIX = "/api/v1"
HEALTH_PATH = f"{API_PREFIX}/health"
ALLOWED_HOSTS = {"127.0.0.1", "localhost"} | {
    value.strip().lower()
    for value in os.environ.get("TIME_TRACKER_ALLOWED_HOSTS", "").split(",")
    if value.strip()
}


def _to_bad_request(exc: ValidationError) -> ValidationError:
    """Фильтры month/from/to — параметры запроса: некорректные дают 400."""
    if exc.code in ("INVALID_MONTH", "INVALID_RANGE", "INVALID_DATE"):
        return BadRequestError(exc.message, code=exc.code, details=exc.details)
    return exc


def _validate_calendar_payload(kind: str, norm_minutes: int) -> None:
    """API-валидация исключения до передачи в CalendarService."""
    if kind == "DAY_OFF":
        if norm_minutes != 0:
            raise ValidationError(
                "Для выходного дня норма должна быть 0",
                code="INVALID_OVERRIDE_NORM",
            )
    elif kind == "WORKDAY":
        if not 1 <= norm_minutes <= 1440:
            raise ValidationError(
                "Норма рабочего дня должна быть в диапазоне 1..1440 минут",
                code="INVALID_OVERRIDE_NORM",
            )


def _interval_payload(interval: Any, now: datetime) -> dict[str, Any]:
    duration = (
        interval.duration_seconds(now)
        if interval.end_at is None
        else interval.duration_seconds()
    )
    return {
        "id": interval.id,
        "start_at": interval.start_at,
        "end_at": interval.end_at,
        "duration_seconds": duration,
        "active": interval.end_at is None and interval.deleted_at is None,
        "version": interval.version,
        "deleted_at": interval.deleted_at,
        "comment": interval.comment,
    }


def _calendar_day_payload(rule: Any) -> dict[str, Any]:
    return {
        "date": rule.date,
        "weekday": rule.weekday,
        "kind": rule.kind,
        "norm_minutes": rule.norm_minutes,
        "comment": rule.comment,
        "source": rule.source,
    }


def create_app(
    repository: SQLiteRepository | None = None,
    clock: Clock | None = None,
    token: str | None = None,
    project_dir: Path | None = None,
    audit_key: bytes | None = None,
) -> FastAPI:
    """Фабрика приложения; все зависимости заменяемы для тестов."""
    base_dir = Path(project_dir) if project_dir is not None else project_root()
    clock_instance: Clock = clock if clock is not None else SystemClock()
    database_backend = getattr(repository, "backend_name", SQLITE)
    if repository is None:
        connection_settings = load_connection()
        database_backend = os.environ.get(
            "TIME_TRACKER_DATABASE_BACKEND",
            connection_settings.database_backend,
        )
        if database_backend == POSTGRESQL:
            from time_tracker.storage.config import postgres_dsn_from_environment
            from time_tracker.storage.identity import resolve_installation_id
            from time_tracker.storage.postgres import PostgresRepository

            try:
                repo = PostgresRepository(
                    postgres_dsn_from_environment(),
                    now=clock_instance.now,
                    backup_dir=base_dir / "data" / "backups",
                    installation_id=resolve_installation_id(base_dir / "data" / "installation-id"),
                )
                repo.initialize()
                repo.create_backup()
            except Exception as exc:
                # Драйвер может включить DSN в сообщение: в лог передаём только класс.
                raise RuntimeError(
                    f"Не удалось инициализировать PostgreSQL ({type(exc).__name__})"
                ) from None
        elif database_backend == SQLITE:
            repo = SQLiteRepository(
                base_dir / "data" / "time-tracker.db",
                now=clock_instance.now,
                backup_dir=base_dir / "data" / "backups",
            )
            repo.initialize()
            BackupManager(
                base_dir / "data" / "time-tracker.db",
                base_dir / "data" / "backups",
                now=clock_instance.now,
            ).daily_backup()
        else:
            raise ValueError("TIME_TRACKER_DATABASE_BACKEND должен быть sqlite или postgresql")
    else:
        repo = repository
    resolved_token = resolve_token(token, base_dir)
    audit = RequestAudit(
        repo,
        AuditTrail(
            repo,
            key=resolve_audit_key(audit_key, base_dir),
            now=clock_instance.now,
        ),
    )
    startup_integrity = audit.trail.verify()
    if not startup_integrity["valid"]:
        logger.error("Целостность журнала аудита нарушена: %s", startup_integrity["error"])

    # Единый WorkSchedule с живым провайдером профиля: нормы во всех
    # динамических расчётах (state/calendar/reports) берутся из текущей
    # сохранённой версии настроек. Если репозиторий ещё не предоставляет
    # get_default_schedule (хвост миграции storage), WorkSchedule работает
    # без провайдера — на встроенном шаблоне домена.
    schedule_provider = getattr(repo, "get_default_schedule", None)
    work_schedule = WorkSchedule(profile_provider=schedule_provider)

    tracking = TrackingService(repo, clock_instance, schedule=work_schedule)
    intervals_service = IntervalService(repo, clock_instance)
    calendar_service = CalendarService(repo, work_schedule)
    report_service = ReportService(
        repo,
        clock_instance,
        schedule=work_schedule,
        reports_path=base_dir / "reports",
    )

    app = FastAPI(
        title="Time Tracker API",
        description="Локальный REST API учёта рабочего времени (127.0.0.1:8765)",
        version=__version__,
    )

    def secured_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["LocalBearer"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "token",
            "description": "Локальный токен из data/api-token; в Swagger указывается без префикса Bearer",
        }
        for path, operations in schema.get("paths", {}).items():
            for operation in operations.values():
                if isinstance(operation, dict):
                    operation["security"] = [] if path == HEALTH_PATH else [{"LocalBearer": []}]
        app.openapi_schema = schema
        return schema

    app.openapi = secured_openapi  # type: ignore[method-assign]
    app.state.repository = repo
    app.state.clock = clock_instance
    app.state.project_dir = base_dir
    app.state.token = resolved_token
    app.state.audit_trail = audit.trail

    def _record_http_error_safely(request: Request, status: int, code: str) -> None:
        try:
            audit.record_http_error(request, status, code)
        except Exception:
            # Не подменяем первичный HTTP-ответ вторичным отказом журнала.
            logger.exception("Не удалось записать HTTP-отказ в журнал аудита")

    @app.middleware("http")
    async def local_perimeter(request: Request, call_next: Callable[[Request], Any]) -> Any:
        request.state.audit_logged = False
        request.state.audit_request_data = None
        raw_installation = request.headers.get(INSTALLATION_HEADER)
        try:
            installation_id = validate_installation_id(raw_installation) if raw_installation else None
        except (ValueError, TypeError):
            with request_audit_context(request):
                response = api_errors.error_response(
                    400, "INVALID_INSTALLATION_ID", "Некорректный идентификатор установки"
                )
                _record_http_error_safely(request, 400, "INVALID_INSTALLATION_ID")
                return response
        with installation_context(installation_id), request_audit_context(request):
            host = request.headers.get("host", "").rsplit(":", 1)[0].lower()
            if host not in ALLOWED_HOSTS:
                response = api_errors.error_response(
                    403, "INVALID_HOST", "Доступ разрешён только с локальной машины"
                )
                _record_http_error_safely(request, 403, "INVALID_HOST")
                return response
            if request.url.path != HEALTH_PATH:
                try:
                    verify_bearer(request.headers.get("authorization"), resolved_token)
                except api_errors.ApiError as exc:
                    response = api_errors.error_response(
                        exc.status_code, exc.code, exc.message, exc.details
                    )
                    _record_http_error_safely(request, exc.status_code, exc.code)
                    return response
            try:
                response = await call_next(request)
            except Exception:
                _record_http_error_safely(request, 500, "INTERNAL_ERROR")
                raise
            if response.status_code >= 400:
                code = getattr(request.state, "audit_error_code", f"HTTP_{response.status_code}")
                _record_http_error_safely(request, response.status_code, code)
            return response

    @app.exception_handler(TimeTrackerError)
    @app.exception_handler(api_errors.ApiError)
    async def _domain_error_handler(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, (TimeTrackerError, api_errors.ApiError))
        request.state.audit_error_code = exc.code
        return api_errors.error_response(
            exc.status_code, exc.code, exc.message, exc.details
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        request.state.audit_error_code = "VALIDATION_ERROR"
        raw_body = await request.body()
        audit.capture_body(request, raw_body)
        request.state.audit_request_hash = compute_request_hash(
            request.method, request.url.path, raw_body
        )
        details = [
            {
                "loc": ".".join(str(part) for part in error.get("loc", [])),
                "msg": error.get("msg", ""),
                "type": error.get("type", ""),
            }
            for error in exc.errors()
        ]
        return api_errors.error_response(
            422, "VALIDATION_ERROR", "Некорректный запрос", {"fields": details}
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            401: "UNAUTHORIZED",
            403: "FORBIDDEN",
        }.get(exc.status_code, "HTTP_ERROR")
        request.state.audit_error_code = code
        return api_errors.error_response(exc.status_code, code, str(exc.detail), {})

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        request.state.audit_error_code = "INTERNAL_ERROR"
        logger.exception("Внутренняя ошибка API")
        return api_errors.error_response(
            500, "INTERNAL_ERROR", "Внутренняя ошибка сервера", {}
        )

    async def _idempotency_context(request: Request) -> tuple[str | None, str]:
        raw_body = await request.body()
        key = request.headers.get("Idempotency-Key")
        request_hash = compute_request_hash(request.method, request.url.path, raw_body)
        audit.capture_body(request, raw_body)
        request.state.audit_idempotency_key = key
        request.state.audit_request_hash = request_hash
        return key, request_hash

    def _run_idempotent(
        key: str | None,
        request_hash: str,
        operation: Callable[[], tuple[int, dict[str, Any]]],
    ) -> tuple[int, dict[str, Any]]:
        def encoded_operation() -> tuple[int, dict[str, Any]]:
            status, body = operation()
            return status, jsonable_encoder(body)

        return audit.run(key, request_hash, encoded_operation)

    @app.get(
        HEALTH_PATH,
        response_model=HealthOut,
        tags=["service"],
        summary="Проверка backend",
    )
    async def health() -> dict[str, Any]:
        return {
            "status": "ok", "version": __version__, "timezone": "Europe/Moscow",
            "database_backend": database_backend,
        }

    @app.get(f"{API_PREFIX}/installation", tags=["service"], summary="UUID текущей установки")
    async def current_installation() -> dict[str, str]:
        return {
            "installation_id": request_installation_id() or repo.current_installation_id(),
        }

    tracking_tags = ["tracking"]

    @app.get(f"{API_PREFIX}/tracking/state", response_model=TrackingStateOut, tags=tracking_tags)
    async def tracking_state() -> dict[str, Any]:
        state = tracking.state()
        active = state["active_interval"]
        now: datetime = state["server_time"]
        today: Any = state["today"]
        return {
            "active": state["active"],
            "active_interval": _interval_payload(active, now) if active else None,
            "today": {
                "date": today.date,
                "worked_seconds": today.worked_seconds,
                "norm_seconds": today.norm_seconds,
                "overtime_seconds": today.overtime_seconds,
                "shortfall_seconds": today.shortfall_seconds,
            },
        }

    @app.post(
        f"{API_PREFIX}/tracking/start",
        response_model=IntervalOut,
        status_code=201,
        tags=tracking_tags,
    )
    async def tracking_start(request: Request, payload: StartBody | None = None) -> Any:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            interval = tracking.start(payload.start_at if payload else None)
            return 201, _interval_payload(interval, clock_instance.now())

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    @app.post(f"{API_PREFIX}/tracking/stop", response_model=IntervalOut, tags=tracking_tags)
    async def tracking_stop(request: Request, payload: StopBody | None = None) -> Any:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            interval = tracking.stop(payload.end_at if payload else None)
            return 200, _interval_payload(interval, clock_instance.now())

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    @app.post(f"{API_PREFIX}/tracking/toggle", response_model=ToggleOut, tags=tracking_tags)
    async def tracking_toggle(request: Request, payload: ToggleBody | None = None) -> Any:
        key, request_hash = await _idempotency_context(request)
        body = payload or ToggleBody()

        def operation() -> tuple[int, dict[str, Any]]:
            action, interval = tracking.toggle(body.start_at or body.end_at)
            return 200, {
                "action": action,
                "interval": _interval_payload(interval, clock_instance.now()),
            }

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    intervals_tags = ["intervals"]

    @app.get(f"{API_PREFIX}/intervals", response_model=IntervalListOut, tags=intervals_tags)
    async def list_intervals(
        month: str | None = Query(default=None),
        date_from: date | None = Query(default=None, alias="from"),
        date_to: date | None = Query(default=None, alias="to"),
        active: bool | None = Query(default=None),
        include_deleted: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        try:
            result = intervals_service.list(
                month=month,
                from_date=date_from,
                to_date=date_to,
                active=active,
                include_deleted=include_deleted,
                limit=limit,
                offset=offset,
            )
        except ValidationError as exc:
            raise _to_bad_request(exc) from exc
        now = clock_instance.now()
        return {
            "items": [_interval_payload(item, now) for item in result["items"]],
            "total": result["total"],
            "limit": result["limit"],
            "offset": result["offset"],
        }

    @app.post(
        f"{API_PREFIX}/intervals",
        response_model=IntervalOut,
        status_code=201,
        tags=intervals_tags,
    )
    async def create_interval(request: Request, payload: IntervalCreateBody) -> Any:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            interval = intervals_service.create(
                payload.start_at, payload.end_at, comment=payload.comment
            )
            return 201, _interval_payload(interval, clock_instance.now())

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    @app.get(
        f"{API_PREFIX}/intervals/{{interval_id}}",
        response_model=IntervalOut,
        tags=intervals_tags,
    )
    async def get_interval(interval_id: int) -> dict[str, Any]:
        interval = intervals_service.get(interval_id)
        return _interval_payload(interval, clock_instance.now())

    @app.patch(
        f"{API_PREFIX}/intervals/{{interval_id}}",
        response_model=IntervalOut,
        tags=intervals_tags,
    )
    async def patch_interval(
        request: Request, interval_id: int, payload: IntervalPatchBody
    ) -> Any:
        key, request_hash = await _idempotency_context(request)
        start_at = payload.start_at if "start_at" in payload.model_fields_set else None
        end_at = payload.end_at if "end_at" in payload.model_fields_set else None
        comment_change = (
            {"comment": payload.comment} if "comment" in payload.model_fields_set else {}
        )

        def operation() -> tuple[int, dict[str, Any]]:
            interval = intervals_service.update(
                interval_id,
                start_at=start_at,
                end_at=end_at,
                version=payload.version,
                **comment_change,
            )
            return 200, _interval_payload(interval, clock_instance.now())

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    @app.delete(f"{API_PREFIX}/intervals/{{interval_id}}", status_code=204, tags=intervals_tags)
    async def delete_interval(request: Request, interval_id: int) -> Response:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            try:
                intervals_service.delete(interval_id)
            except ConflictError as exc:
                if exc.code == "INTERVAL_ALREADY_DELETED":
                    raise api_errors.ApiError(
                        404, "INTERVAL_NOT_FOUND", "Интервал не найден", exc.details
                    ) from exc
                raise
            return 204, {}

        _run_idempotent(key, request_hash, operation)
        return Response(status_code=204)

    @app.post(
        f"{API_PREFIX}/intervals/{{interval_id}}/restore",
        response_model=IntervalOut,
        tags=intervals_tags,
    )
    async def restore_interval(request: Request, interval_id: int) -> Any:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            interval = intervals_service.restore(interval_id)
            return 200, _interval_payload(interval, clock_instance.now())

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    calendar_tags = ["calendar"]

    @app.get(f"{API_PREFIX}/calendar/days", response_model=CalendarMonthOut, tags=calendar_tags)
    async def calendar_days(month: str = Query(...)) -> dict[str, Any]:
        try:
            days = calendar_service.days(month)
        except ValidationError as exc:
            raise _to_bad_request(exc) from exc
        return {
            "month": month,
            "days": [_calendar_day_payload(rule) for rule in days],
        }

    @app.get(
        f"{API_PREFIX}/calendar/days/{{day}}",
        response_model=CalendarDayOut,
        tags=calendar_tags,
    )
    async def calendar_day(day: date) -> dict[str, Any]:
        return _calendar_day_payload(calendar_service.day(day))

    @app.put(
        f"{API_PREFIX}/calendar/days/{{day}}",
        response_model=CalendarDayOut,
        tags=calendar_tags,
    )
    async def put_calendar_day(request: Request, day: date, payload: CalendarPutBody) -> Any:
        key, request_hash = await _idempotency_context(request)
        _validate_calendar_payload(payload.kind, payload.norm_minutes)

        def operation() -> tuple[int, dict[str, Any]]:
            rule = calendar_service.put(
                day,
                payload.kind,
                payload.norm_minutes,
                payload.comment,
            )
            return 200, _calendar_day_payload(rule)

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    @app.delete(f"{API_PREFIX}/calendar/days/{{day}}", status_code=204, tags=calendar_tags)
    async def delete_calendar_day(request: Request, day: date) -> Response:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            if repo.get_override(day) is None:
                raise api_errors.ApiError(
                    404, "OVERRIDE_NOT_FOUND", "Исключение для даты не найдено"
                )
            calendar_service.reset(day)
            return 204, {}

        _run_idempotent(key, request_hash, operation)
        return Response(status_code=204)

    @app.post(
        f"{API_PREFIX}/calendar/transfer",
        response_model=CalendarTransferOut,
        tags=calendar_tags,
    )
    async def transfer_calendar_day(
        request: Request, payload: CalendarTransferBody
    ) -> Any:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            source_rule, target_rule = calendar_service.transfer(
                payload.source_date, payload.target_date, payload.comment
            )
            return 200, {
                "source": _calendar_day_payload(source_rule),
                "target": _calendar_day_payload(target_rule),
            }

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    reports_tags = ["reports"]

    @app.post(f"{API_PREFIX}/reports/monthly", response_model=ReportOut, tags=reports_tags)
    async def monthly_report(request: Request, payload: ReportRequest) -> Any:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            try:
                result = report_service.generate(
                    payload.month,
                    include_active=payload.include_active,
                    save_to_file=payload.save_to_file,
                )
            except ValidationError as exc:
                if exc.code == "REPORT_PERIOD_IN_FUTURE":
                    raise BadRequestError(
                        "Отчёт за будущий месяц не поддерживается",
                        code="REPORT_PERIOD_IN_FUTURE",
                    ) from exc
                raise
            return 200, {
                "month": result.month,
                "generated_at": result.generated_at,
                "markdown": result.markdown,
                "file_path": str(result.file_path) if result.file_path else None,
                "interim": result.interim,
            }

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    audit_tags = ["audit"]

    @app.get(f"{API_PREFIX}/audit/events", response_model=AuditListOut, tags=audit_tags)
    async def get_audit_events(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        before_id: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        items, total = audit.trail.list_events(
            limit=limit, offset=offset, before_id=before_id
        )
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @app.get(f"{API_PREFIX}/audit/integrity", response_model=AuditIntegrityOut, tags=audit_tags)
    async def get_audit_integrity() -> dict[str, Any]:
        return audit.trail.verify()

    settings_tags = ["settings"]

    @app.get(
        f"{API_PREFIX}/settings/defaults",
        response_model=DefaultSettingsEnvelopeOut,
        tags=settings_tags,
        summary="Текущий единый профиль норм и рабочего времени",
    )
    async def get_default_settings() -> dict[str, Any]:
        return repo.get_default_settings().to_dict()

    @app.put(
        f"{API_PREFIX}/settings/defaults",
        response_model=DefaultSettingsEnvelopeOut,
        tags=settings_tags,
        summary="Обновить единый профиль (оптимистичная блокировка по version)",
    )
    async def put_default_settings(request: Request, payload: SettingsPutBody) -> Any:
        key, request_hash = await _idempotency_context(request)

        def operation() -> tuple[int, dict[str, Any]]:
            schedule = DefaultSchedule.from_dict(payload.schedule.model_dump())
            envelope = repo.update_default_settings(
                schedule, payload.version, updated_at=clock_instance.now()
            )
            return 200, envelope.to_dict()

        status, body = _run_idempotent(key, request_hash, operation)
        return JSONResponse(status_code=status, content=body)

    return app
