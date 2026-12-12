"""SQLite-хранилище Time Tracker: транзакции, CRUD, миграции (TZ.md §8, §12, §15)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..domain.errors import ConflictError, NotFoundError, ValidationError
from ..domain.models import CalendarOverride, WorkInterval
from ..domain.settings import DefaultSchedule, DefaultSettingsEnvelope
from ..domain.time import format_moscow, moscow_now, parse_moscow_datetime, require_moscow_datetime
from . import settings as settings_storage
from .identity import request_installation_id, resolve_installation_id

_MOSCOW = ZoneInfo("Europe/Moscow")

_SCHEMA_VERSION = 5
_COMMENT_UNCHANGED = object()

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE IF NOT EXISTS work_intervals (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            start_at    TEXT NOT NULL,
            end_at      TEXT,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            version     INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
            deleted_at  TEXT
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_one_active_interval
            ON work_intervals ((1))
            WHERE end_at IS NULL AND deleted_at IS NULL
        """,
        "CREATE INDEX IF NOT EXISTS ix_intervals_start_at ON work_intervals (start_at)",
        "CREATE INDEX IF NOT EXISTS ix_intervals_end_at ON work_intervals (end_at)",
        "CREATE INDEX IF NOT EXISTS ix_intervals_deleted_at ON work_intervals (deleted_at)",
        """
        CREATE TABLE IF NOT EXISTS calendar_overrides (
            date         TEXT PRIMARY KEY,
            kind         TEXT NOT NULL CHECK (kind IN ('WORKDAY', 'DAY_OFF')),
            norm_minutes INTEGER NOT NULL CHECK (norm_minutes >= 0 AND norm_minutes <= 1440
                                                AND (kind != 'DAY_OFF' OR norm_minutes = 0)),
            comment      TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            key           TEXT PRIMARY KEY,
            request_hash  TEXT NOT NULL,
            status        INTEGER NOT NULL,
            response_body TEXT,
            created_at    TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """,
    ),
    # v2: операторы резолвятся через settings_storage.migration_2_statements()
    # в момент применения (см. _migrate).
    2: (),
    # v3: необязательный комментарий к рабочему интервалу.
    3: ("ALTER TABLE work_intervals ADD COLUMN comment TEXT",),
    # v4: append-only аудит API. HMAC/цепочку вычисляет storage.audit.
    4: (
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            event_id         INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at      TEXT NOT NULL,
            actor            TEXT NOT NULL,
            user_agent       TEXT,
            method           TEXT NOT NULL,
            action           TEXT NOT NULL,
            path             TEXT NOT NULL,
            entity_type      TEXT NOT NULL,
            entity_id        TEXT,
            request_json     TEXT,
            response_status  INTEGER NOT NULL CHECK (response_status BETWEEN 100 AND 599),
            response_json    TEXT,
            outcome          TEXT NOT NULL CHECK (outcome IN ('SUCCESS', 'REPLAYED', 'ERROR')),
            error_code       TEXT,
            idempotency_key_hash TEXT,
            request_hash     TEXT NOT NULL,
            previous_hash    TEXT NOT NULL,
            entry_hash       TEXT NOT NULL UNIQUE
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_audit_occurred_at ON audit_events (occurred_at)",
        "CREATE INDEX IF NOT EXISTS ix_audit_entity ON audit_events (entity_type, entity_id)",
        "CREATE INDEX IF NOT EXISTS ix_audit_action ON audit_events (action)",
        """
        CREATE TRIGGER IF NOT EXISTS audit_events_no_update
        BEFORE UPDATE ON audit_events
        BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
        BEFORE DELETE ON audit_events
        BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END
        """,
    ),
    # v5: идентификатор установки. Источник старого аудита вычисляется без
    # UPDATE, чтобы сохранить запрещённые append-only триггеры и HMAC-хэши.
    5: (
        "ALTER TABLE work_intervals ADD COLUMN installation_id TEXT",
        "ALTER TABLE idempotency_keys ADD COLUMN installation_id TEXT",
        "ALTER TABLE audit_events ADD COLUMN installation_id TEXT",
        "DROP INDEX IF EXISTS uq_one_active_interval",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_one_active_interval
            ON work_intervals (COALESCE(installation_id, ''))
            WHERE end_at IS NULL AND deleted_at IS NULL
        """,
        "CREATE INDEX IF NOT EXISTS ix_intervals_installation ON work_intervals (installation_id)",
    ),
}


class SQLiteRepository:
    backend_name = "sqlite"

    """Единственная точка доступа к data/time-tracker.db.

    Все мутации выполняются внутри ``write_transaction`` (BEGIN IMMEDIATE
    под потоковым RLock); чтения — прямые SELECT на том же соединении.
    Метки времени хранятся в формате ISO с ``+03:00``.
    """

    def __init__(
        self,
        db_path: Path | str,
        now: Callable[[], datetime] = moscow_now,
        *,
        backup_dir: Path | str | None = None,
        installation_id: str | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._now = now
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._tx_depth = 0
        self._backup_dir = Path(backup_dir) if backup_dir is not None else self._db_path.parent / "backups"
        self._installation_id = installation_id or resolve_installation_id(
            self._backup_dir.parent / "installation-id"
        )

    def current_installation_id(self) -> str:
        """UUID для управления конкурентностью, не граница авторизации.

        Настройки, профиль, календарь и отчёты одного владельца общие для всех
        установок с одинаковым Bearer-токеном. Namespace применяется только к
        активным интервалам, проверке пересечений и идемпотентности.
        """
        return request_installation_id() or self._installation_id

    def idempotency_namespace(self, key: str) -> str:
        return f"{self.current_installation_id()}:{key}"

    # ------------------------------------------------------------------ init

    def initialize(self) -> None:
        if self._conn is not None:
            return
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        had_data = self._db_path.exists() and self._db_path.stat().st_size > 0
        self._conn = sqlite3.connect(
            self._db_path,
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._migrate(had_data)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._tx_depth = 0

    @property
    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Хранилище не инициализировано; вызовите initialize()")
        return self._conn

    # ------------------------------------------------------------ migrations

    def _applied_versions(self) -> set[int]:
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        rows = self._connection.execute("SELECT version FROM schema_migrations").fetchall()
        return {int(row["version"]) for row in rows}

    def _migrate(self, had_data: bool) -> None:
        from .backups import BackupManager

        applied_versions = self._applied_versions()
        pending = [v for v in sorted(_MIGRATIONS) if v not in applied_versions]
        if not pending:
            return
        if had_data:
            BackupManager(self._db_path, self._backup_dir, now=self._now).create_backup()
        with self.write_transaction():
            for version in pending:
                if version > 1 and version - 1 not in applied_versions:
                    # После сбоя промежуточной миграции не применять поздние
                    # изменения поверх неполной схемы.
                    break
                statements = _MIGRATIONS[version]
                if version == 2:
                    # Резолв в момент применения: позволяет откатить частично
                    # начавшуюся миграцию v2 (undo для failed apply).
                    statements = settings_storage.migration_2_statements()
                for statement in statements:
                    self._connection.execute(statement)
                if version == 5:
                    # Все существующие интервалы принадлежат этой первой установке.
                    # Namespace старых ключей также сохраняет безопасный replay.
                    self._connection.execute(
                        "UPDATE work_intervals SET installation_id = ? WHERE installation_id IS NULL",
                        (self._installation_id,),
                    )
                    self._connection.execute(
                        "UPDATE idempotency_keys SET key = ? || key, installation_id = ? "
                        "WHERE installation_id IS NULL",
                        (self._installation_id + ":", self._installation_id),
                    )
                self._connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, format_moscow(self._now())),
                )
                applied_versions.add(version)

    # ----------------------------------------------------------- transactions

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Пишущая транзакция: BEGIN IMMEDIATE, вложенность через reentrant-счётчик.

        Вложенный вызов не начинает новую транзакцию и не завершает внешнюю;
        откат выполняет владелец внешней транзакции.
        """
        with self._lock:
            conn = self._connection
            if self._tx_depth > 0:
                self._tx_depth += 1
                try:
                    yield conn
                finally:
                    self._tx_depth -= 1
                return
            self._tx_depth = 1
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                # COMMIT тоже может упасть: нельзя оставлять активную
                # транзакцию и tx_depth=1 для следующих операций соединения.
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                finally:
                    self._tx_depth = 0
                raise
            else:
                self._tx_depth = 0

    # ------------------------------------------------------------- validation

    def _check_not_future(self, value: datetime, *, field_name: str) -> None:
        if value > self._now():
            raise ValidationError(
                f"{field_name} не может быть в будущем",
                code="FUTURE_TIMESTAMP_NOT_ALLOWED",
                details={"field": field_name, "value": format_moscow(value)},
            )

    def _check_bounds(self, start_at: datetime, end_at: datetime | None) -> None:
        start_at = require_moscow_datetime(start_at)
        self._check_not_future(start_at, field_name="start_at")
        if end_at is None:
            return
        end_at = require_moscow_datetime(end_at)
        if end_at <= start_at:
            raise ValidationError(
                "end_at должен быть строго позже start_at",
                code="INVALID_INTERVAL_BOUNDS",
                details={"start_at": format_moscow(start_at), "end_at": format_moscow(end_at)},
            )
        self._check_not_future(end_at, field_name="end_at")

    # ------------------------------------------------------------ row -> model

    def _interval_from_row(self, row: sqlite3.Row) -> WorkInterval:
        return WorkInterval(
            id=int(row["id"]),
            start_at=parse_moscow_datetime(row["start_at"]),
            end_at=parse_moscow_datetime(row["end_at"]) if row["end_at"] is not None else None,
            created_at=parse_moscow_datetime(row["created_at"]),
            updated_at=parse_moscow_datetime(row["updated_at"]),
            version=int(row["version"]),
            deleted_at=parse_moscow_datetime(row["deleted_at"]) if row["deleted_at"] is not None else None,
            comment=row["comment"],
        )

    # -------------------------------------------------------------- intervals

    def _overlap_conflicts(
        self, start_at: datetime, end_at: datetime | None, *, exclude_id: int | None = None
    ) -> list[int]:
        sql = (
            "SELECT id FROM work_intervals "
            "WHERE deleted_at IS NULL AND id != ? AND installation_id = ? "
            "AND (end_at IS NULL OR end_at > ?) "
            "AND (? IS NULL OR start_at < ?)"
        )
        rows = self._connection.execute(
            sql,
            (
                exclude_id if exclude_id is not None else -1,
                self.current_installation_id(),
                format_moscow(start_at),
                format_moscow(end_at) if end_at is not None else None,
                format_moscow(end_at) if end_at is not None else None,
            ),
        ).fetchall()
        return [int(row["id"]) for row in rows]

    def _raise_overlap(self, ids: list[int]) -> None:
        raise ConflictError(
            "Интервал пересекается с существующей записью",
            code="INTERVAL_OVERLAP",
            details={"conflicting_interval_ids": ids},
        )

    def _ensure_no_active(self) -> None:
        row = self._connection.execute(
            "SELECT id FROM work_intervals "
            "WHERE end_at IS NULL AND deleted_at IS NULL AND installation_id = ?",
            (self.current_installation_id(),)
        ).fetchone()
        if row is not None:
            raise ConflictError(
                "Активный интервал уже существует",
                code="ACTIVE_INTERVAL_EXISTS",
                details={"active_interval_id": int(row["id"])},
            )

    def start_interval(self, start_at: datetime, created_at: datetime) -> WorkInterval:
        start_at = require_moscow_datetime(start_at)
        created_at = require_moscow_datetime(created_at)
        self._check_not_future(start_at, field_name="start_at")
        with self.write_transaction():
            self._ensure_no_active()
            conflicts = self._overlap_conflicts(start_at, None)
            if conflicts:
                self._raise_overlap(conflicts)
            cursor = self._connection.execute(
                "INSERT INTO work_intervals "
                "(installation_id, start_at, end_at, created_at, updated_at, version, deleted_at) "
                "VALUES (?, ?, NULL, ?, ?, 1, NULL)",
                (
                    self.current_installation_id(),
                    format_moscow(start_at), format_moscow(created_at), format_moscow(created_at),
                ),
            )
            return self.get_interval(int(cursor.lastrowid))

    def stop_interval(self, end_at: datetime, updated_at: datetime) -> WorkInterval:
        end_at = require_moscow_datetime(end_at)
        updated_at = require_moscow_datetime(updated_at)
        with self.write_transaction():
            row = self._connection.execute(
                "SELECT * FROM work_intervals "
                "WHERE end_at IS NULL AND deleted_at IS NULL AND installation_id = ?",
                (self.current_installation_id(),),
            ).fetchone()
            if row is None:
                raise ConflictError(
                    "Активный интервал отсутствует",
                    code="NO_ACTIVE_INTERVAL",
                )
            interval = self._interval_from_row(row)
            self._check_bounds(interval.start_at, end_at)
            conflicts = self._overlap_conflicts(interval.start_at, end_at, exclude_id=int(row["id"]))
            if conflicts:
                self._raise_overlap(conflicts)
            self._connection.execute(
                "UPDATE work_intervals SET end_at = ?, updated_at = ?, version = version + 1 WHERE id = ?",
                (format_moscow(end_at), format_moscow(updated_at), int(row["id"])),
            )
            return self.get_interval(int(row["id"]))

    def get_active_interval(self) -> WorkInterval | None:
        row = self._connection.execute(
            "SELECT * FROM work_intervals "
            "WHERE end_at IS NULL AND deleted_at IS NULL AND installation_id = ?",
            (self.current_installation_id(),)
        ).fetchone()
        return self._interval_from_row(row) if row is not None else None


    def create_interval(
        self,
        start_at: datetime,
        end_at: datetime,
        created_at: datetime,
        *,
        comment: str | None = None,
    ) -> WorkInterval:
        start_at = require_moscow_datetime(start_at)
        end_at = require_moscow_datetime(end_at)
        created_at = require_moscow_datetime(created_at)
        self._check_bounds(start_at, end_at)
        with self.write_transaction():
            conflicts = self._overlap_conflicts(start_at, end_at)
            if conflicts:
                self._raise_overlap(conflicts)
            cursor = self._connection.execute(
                "INSERT INTO work_intervals "
                "(installation_id, start_at, end_at, created_at, updated_at, version, deleted_at, comment) "
                "VALUES (?, ?, ?, ?, ?, 1, NULL, ?)",
                (
                    self.current_installation_id(),
                    format_moscow(start_at),
                    format_moscow(end_at),
                    format_moscow(created_at),
                    format_moscow(created_at),
                    comment,
                ),
            )
            return self.get_interval(int(cursor.lastrowid))

    def get_interval(self, interval_id: int) -> WorkInterval:
        row = self._connection.execute(
            "SELECT * FROM work_intervals WHERE id = ?", (int(interval_id),)
        ).fetchone()
        if row is None:
            raise NotFoundError(
                f"Интервал {interval_id} не найден",
                code="INTERVAL_NOT_FOUND",
                details={"interval_id": interval_id},
            )
        return self._interval_from_row(row)

    def _interval_filter_sql(
        self,
        *,
        month: str | None,
        date_from: date | None,
        date_to: date | None,
        active: bool | None,
        include_deleted: bool,
        installation_scoped: bool = False,
    ) -> tuple[str, list[Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if not include_deleted:
            conditions.append("deleted_at IS NULL")
        if installation_scoped:
            conditions.append("installation_id = ?")
            params.append(self.current_installation_id())
        if active is True:
            conditions.append("end_at IS NULL")
        elif active is False:
            conditions.append("end_at IS NOT NULL")

        range_start: datetime | None = None
        range_end_exclusive: datetime | None = None
        if month is not None:
            month_start = _parse_month(month)
            range_start = month_start
            range_end_exclusive = _next_month(month_start)
        if date_from is not None:
            day_start = _day_start(date_from)
            range_start = day_start if range_start is None else max(range_start, day_start)
        if date_to is not None:
            day_end = _day_start(date_to) + timedelta(days=1)
            range_end_exclusive = day_end if range_end_exclusive is None else min(range_end_exclusive, day_end)

        if range_start is not None:
            conditions.append("(end_at IS NULL OR end_at > ?)")
            params.append(format_moscow(range_start))
        if range_end_exclusive is not None:
            conditions.append("start_at < ?")
            params.append(format_moscow(range_end_exclusive))

        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        return where, params

    def list_intervals(
        self,
        *,
        month: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        active: bool | None = None,
        include_deleted: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[WorkInterval], int]:
        if limit < 1 or offset < 0:
            raise ValidationError("Некорректные параметры пагинации", code="INVALID_PAGINATION")
        where, params = self._interval_filter_sql(
            month=month,
            date_from=date_from,
            date_to=date_to,
            active=active,
            include_deleted=include_deleted,
        )
        total = int(
            self._connection.execute(f"SELECT COUNT(*) FROM work_intervals{where}", params).fetchone()[0]
        )
        rows = self._connection.execute(
            f"SELECT * FROM work_intervals{where} ORDER BY start_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return [self._interval_from_row(row) for row in rows], total

    def list_for_range(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        month: str | None = None,
        include_deleted: bool = False,
        installation_scoped: bool = False,
    ) -> list[WorkInterval]:
        where, params = self._interval_filter_sql(
            month=month,
            date_from=date_from,
            date_to=date_to,
            active=None,
            include_deleted=include_deleted,
            installation_scoped=installation_scoped,
        )
        rows = self._connection.execute(
            f"SELECT * FROM work_intervals{where} ORDER BY start_at ASC, id ASC", params
        ).fetchall()
        return [self._interval_from_row(row) for row in rows]

    def update_interval(
        self,
        interval_id: int,
        *,
        start_at: datetime | None,
        end_at: datetime | None,
        expected_version: int,
        updated_at: datetime,
        comment: str | None | object = _COMMENT_UNCHANGED,
    ) -> WorkInterval:
        updated_at = require_moscow_datetime(updated_at)
        with self.write_transaction():
            current = self.get_interval(interval_id)
            if int(current.version) != int(expected_version):
                raise ConflictError(
                    "Конфликт версии: запись изменена другим клиентом",
                    code="VERSION_CONFLICT",
                    details={
                        "interval_id": interval_id,
                        "expected_version": expected_version,
                        "actual_version": current.version,
                    },
                )
            new_start = require_moscow_datetime(start_at) if start_at is not None else current.start_at
            new_end = require_moscow_datetime(end_at) if end_at is not None else current.end_at
            new_comment = current.comment if comment is _COMMENT_UNCHANGED else comment
            self._check_bounds(new_start, new_end)
            conflicts = self._overlap_conflicts(new_start, new_end, exclude_id=interval_id)
            if conflicts:
                self._raise_overlap(conflicts)
            if new_end is None and current.end_at is not None:
                self._ensure_no_active()
            self._connection.execute(
                "UPDATE work_intervals SET start_at = ?, end_at = ?, comment = ?, "
                "updated_at = ?, version = version + 1 WHERE id = ?",
                (
                    format_moscow(new_start),
                    format_moscow(new_end) if new_end is not None else None,
                    new_comment,
                    format_moscow(updated_at),
                    interval_id,
                ),
            )
            return self.get_interval(interval_id)

    def delete_interval(self, interval_id: int, deleted_at: datetime) -> WorkInterval:
        deleted_at = require_moscow_datetime(deleted_at)
        self._check_not_future(deleted_at, field_name="deleted_at")
        with self.write_transaction():
            current = self.get_interval(interval_id)
            if current.deleted_at is not None:
                raise ConflictError(
                    f"Интервал {interval_id} уже удалён",
                    code="INTERVAL_ALREADY_DELETED",
                    details={"interval_id": interval_id},
                )
            self._connection.execute(
                "UPDATE work_intervals SET deleted_at = ?, updated_at = ?, version = version + 1 WHERE id = ?",
                (format_moscow(deleted_at), format_moscow(deleted_at), interval_id),
            )
            return self.get_interval(interval_id)

    def restore_interval(self, interval_id: int, updated_at: datetime) -> WorkInterval:
        updated_at = require_moscow_datetime(updated_at)
        self._check_not_future(updated_at, field_name="updated_at")
        with self.write_transaction():
            current = self.get_interval(interval_id)
            if current.deleted_at is None:
                raise ConflictError(
                    f"Интервал {interval_id} не удалён",
                    code="INTERVAL_NOT_DELETED",
                    details={"interval_id": interval_id},
                )
            self._check_bounds(current.start_at, current.end_at)
            if current.end_at is None:
                self._ensure_no_active()
            conflicts = self._overlap_conflicts(current.start_at, current.end_at, exclude_id=interval_id)
            if conflicts:
                self._raise_overlap(conflicts)
            self._connection.execute(
                "UPDATE work_intervals SET deleted_at = NULL, updated_at = ?, version = version + 1 WHERE id = ?",
                (format_moscow(updated_at), interval_id),
            )
            return self.get_interval(interval_id)

    # -------------------------------------------------------------- calendar

    def get_override(self, day: date) -> CalendarOverride | None:
        row = self._connection.execute(
            "SELECT * FROM calendar_overrides WHERE date = ?", (day.isoformat(),)
        ).fetchone()
        return _override_from_row(row) if row is not None else None

    def list_overrides(self, *, month: str | None = None) -> list[CalendarOverride]:
        if month is None:
            rows = self._connection.execute("SELECT * FROM calendar_overrides ORDER BY date ASC").fetchall()
        else:
            month_start = _parse_month(month)
            month_end = _next_month(month_start)
            rows = self._connection.execute(
                "SELECT * FROM calendar_overrides WHERE date >= ? AND date < ? ORDER BY date ASC",
                (month_start.date().isoformat(), month_end.date().isoformat()),
            ).fetchall()
        return [_override_from_row(row) for row in rows]

    def put_override(self, override: CalendarOverride) -> CalendarOverride:
        _validate_override(override)
        with self.write_transaction():
            self._connection.execute(
                "INSERT INTO calendar_overrides (date, kind, norm_minutes, comment) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(date) DO UPDATE SET kind = excluded.kind, norm_minutes = excluded.norm_minutes, "
                "comment = excluded.comment",
                (override.date.isoformat(), override.kind, override.norm_minutes, override.comment),
            )
        return self.get_override(override.date)  # type: ignore[return-value]

    def delete_override(self, day: date) -> bool:
        with self.write_transaction():
            cursor = self._connection.execute(
                "DELETE FROM calendar_overrides WHERE date = ?", (day.isoformat(),)
            )
            return cursor.rowcount > 0

    # ------------------------------------------------------ default settings

    def get_default_settings(self) -> DefaultSettingsEnvelope:
        """Профиль настроек по умолчанию; при отсутствии — default + version 1."""
        row = self._connection.execute(
            "SELECT * FROM app_defaults WHERE id = 1"
        ).fetchone()
        if row is None:
            return DefaultSettingsEnvelope(
                schedule=DefaultSchedule.default(),
                version=1,
                updated_at=self._now(),
            )
        return settings_storage.envelope_from_row(row)

    def get_default_schedule(self) -> DefaultSchedule:
        """Профиль без envelope; может служить provider для WorkSchedule."""
        return self.get_default_settings().schedule

    def update_default_settings(
        self,
        schedule: DefaultSchedule,
        expected_version: int,
        updated_at: datetime | None = None,
    ) -> DefaultSettingsEnvelope:
        """Атомарная запись профиля с optimistic-lock по версии.

        Одна ``write_transaction`` (BEGIN IMMEDIATE); несовпадение
        ``expected_version`` даёт ``ConflictError`` с кодом
        ``SETTINGS_VERSION_CONFLICT``; версия возрастает ровно на 1.
        """
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise ValidationError(
                "Версия настроек должна быть целым числом >= 1",
                code="INVALID_SETTINGS_VERSION",
                details={"expected_version": expected_version},
            )
        if expected_version < 1:
            raise ValidationError(
                "Версия настроек должна быть целым числом >= 1",
                code="INVALID_SETTINGS_VERSION",
                details={"expected_version": expected_version},
            )
        if not isinstance(schedule, DefaultSchedule):
            raise ValidationError(
                "schedule должен быть DefaultSchedule", code="INVALID_PROFILE"
            )
        if updated_at is None:
            stamp = self._now()
        else:
            stamp = require_moscow_datetime(updated_at)
            self._check_not_future(stamp, field_name="updated_at")
        payload = json.dumps(schedule.to_dict(), ensure_ascii=False)
        with self.write_transaction():
            row = self._connection.execute(
                "SELECT version FROM app_defaults WHERE id = 1"
            ).fetchone()
            if row is None:
                if expected_version != 1:
                    raise ConflictError(
                        "Конфликт версии настроек: профиль уже создан другим клиентом",
                        code="SETTINGS_VERSION_CONFLICT",
                        details={"expected_version": expected_version, "actual_version": None},
                    )
                self._connection.execute(
                    "INSERT INTO app_defaults (id, schedule_json, version, updated_at) "
                    "VALUES (1, ?, ?, ?)",
                    (payload, expected_version + 1, format_moscow(stamp)),
                )
            else:
                actual = int(row["version"])
                if actual != expected_version:
                    raise ConflictError(
                        "Конфликт версии настроек: профиль изменён другим клиентом",
                        code="SETTINGS_VERSION_CONFLICT",
                        details={
                            "expected_version": expected_version,
                            "actual_version": actual,
                        },
                    )
                self._connection.execute(
                    "UPDATE app_defaults SET schedule_json = ?, version = version + 1, "
                    "updated_at = ? WHERE id = 1",
                    (payload, format_moscow(stamp)),
                )
            return self.get_default_settings()

    # ------------------------------------------------------------------ end

    # ----------------------------------------------------------- idempotency

    def run_idempotent(
        self,
        key: str,
        request_hash: str,
        operation: Callable[[], tuple[int, dict | None]],
    ) -> tuple[int, dict | None, bool]:
        """Выполнить операцию под ключом идемпотентности.

        Возвращает ``(status, body, replayed)``. Повтор с тем же ключом и хэшем
        возвращает сохранённый результат, не вызывая ``operation``. Повтор с
        другим телом — ConflictError ``IDEMPOTENCY_KEY_REUSED``.
        """
        if not key:
            raise ValidationError("Ключ идемпотентности не может быть пустым", code="INVALID_IDEMPOTENCY_KEY")
        key = self.idempotency_namespace(key)
        with self.write_transaction():
            row = self._connection.execute(
                "SELECT * FROM idempotency_keys WHERE key = ?", (key,)
            ).fetchone()
            if row is not None:
                if row["request_hash"] != request_hash:
                    raise ConflictError(
                        "Ключ идемпотентности уже использован с другим телом запроса",
                        code="IDEMPOTENCY_KEY_REUSED",
                        details={"key": key},
                    )
                body = json.loads(row["response_body"]) if row["response_body"] is not None else None
                return int(row["status"]), body, True
            status, body = operation()
            self._connection.execute(
                "INSERT INTO idempotency_keys "
                "(key, installation_id, request_hash, status, response_body, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key,
                    self.current_installation_id(),
                    request_hash,
                    int(status),
                    json.dumps(body, ensure_ascii=False) if body is not None else None,
                    format_moscow(self._now()),
                ),
            )
            return status, body, False


# ------------------------------------------------------------------ helpers


def _validate_override(override: CalendarOverride) -> None:
    if override.kind == "DAY_OFF":
        if override.norm_minutes != 0:
            raise ValidationError(
                "Для DAY_OFF норма должна быть равна 0",
                code="INVALID_OVERRIDE_NORM",
                details={"kind": override.kind, "norm_minutes": override.norm_minutes},
            )
    elif override.kind == "WORKDAY":
        if not 1 <= override.norm_minutes <= 1440:
            raise ValidationError(
                "Для WORKDAY норма должна быть в диапазоне 1..1440 минут",
                code="INVALID_OVERRIDE_NORM",
                details={"kind": override.kind, "norm_minutes": override.norm_minutes},
            )
    else:
        raise ValidationError(
            "kind должен быть WORKDAY или DAY_OFF",
            code="INVALID_OVERRIDE_KIND",
            details={"kind": override.kind},
        )


def _override_from_row(row: sqlite3.Row) -> CalendarOverride:
    return CalendarOverride(
        date=date.fromisoformat(row["date"]),
        kind=row["kind"],
        norm_minutes=int(row["norm_minutes"]),
        comment=row["comment"],
    )


def _parse_month(month: str) -> datetime:
    if not isinstance(month, str):
        raise ValidationError("month должен быть строкой формата YYYY-MM", code="INVALID_MONTH")
    parts = month.split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise ValidationError("month должен быть в формате YYYY-MM", code="INVALID_MONTH")
    try:
        year, mon = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValidationError("month должен быть в формате YYYY-MM", code="INVALID_MONTH") from exc
    if not 1 <= mon <= 12:
        raise ValidationError("Некорректный месяц", code="INVALID_MONTH")
    return datetime(year, mon, 1, tzinfo=_MOSCOW)


def _next_month(month_start: datetime) -> datetime:
    year, mon = month_start.year, month_start.month
    if mon == 12:
        return month_start.replace(year=year + 1, month=1)
    return month_start.replace(month=mon + 1)


def _day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=_MOSCOW)
