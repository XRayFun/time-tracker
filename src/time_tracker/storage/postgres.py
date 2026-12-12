"""PostgreSQL-хранилище Time Tracker: центральный backend для нескольких установок.

Наследует ``SQLiteRepository`` и переиспользует его логику (валидация,
фильтры, service-методы) без изменения исходников; отличаются только
транспорт и схема миграций. ``SQLiteRepository`` остаётся источником истины
по поведению методов.

Ключевые отличия от SQLite-варианта:

- DSN передаётся аргументом (строка/kwargs psycopg) и **никогда** не
  печатается и не пишется в логи; секреты — вне логов и бэкапов.
- Соединение в ``autocommit=True``: транзакции управляются явно
  (``BEGIN``/``COMMIT``/``ROLLBACK`` в ``write_transaction``). PostgreSQL не
  имеет ``BEGIN IMMEDIATE`` — вместо него каждая пишущая транзакция сразу
  после ``BEGIN`` берёт ``pg_advisory_xact_lock`` со стабильным ключом
  namespace'а, что сериализует писателей (в т.ч. append-only аудит с
  вычислением ``last event id + 1`` и цепочкой HMAC) между процессами без
  опоры на глобальный мьютекс процесса.
- SQL SQLite-стиля преобразуется безопасно: ``?`` -> ``%s``, именованные
  ``:field`` -> ``%(field)s`` (каст ``::`` и литералы не затрагиваются).
  Произвольный пользовательский SQL через этот слой не проходит — все
  операции идут через API репозитория.
- ``cursor.lastrowid`` в PostgreSQL нет: вставки интервалов переопределены
  на ``INSERT ... RETURNING id``; остальные get/update-методы наследуются.
- Схема — PG-версии миграций 1..5 (те же таблицы/индексы/check'и; частичный
  уникальный индекс активного интервала по установке; backfill owner'а в v5
  с переименованием ключей идемпотентности; NOT NULL после backfill для
  work_intervals/idempotency_keys; аудит остаётся nullable без UPDATE);
  append-only триггеры аудита — PL/pgSQL. ``schema_migrations`` содержит
  ровно [1..5].
- Бэкап — ``create_backup()``: локальный JSON(.gz)-снимок таблиц и
  schema_migrations под ``backup_dir`` (режим 600 — best effort). SQLite
  ``BackupManager`` не вызывается никогда.
- Идентификация: пересечения и активный интервал считаются в рамках
  ``X-TimeTracker-Installation`` (``request_installation_id()`` или
  ``current_installation_id()`` как fallback) — унаследовано без изменений;
  идемпотентность — namespace ``UUID:client_key``.

Ограничения: одна соединение на экземпляр (как в SQLite-версии); строки
оборачиваются в ``PgRow`` (индексация int/str, ``keys()``, ``dict(row)``,
``get``); DateTime значения в БД хранятся TEXT в том же московском ISO
формате, что и в SQLite.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ..domain.models import WorkInterval
from ..domain.time import format_moscow, moscow_now, require_moscow_datetime
from . import settings as settings_storage
from .repository import SQLiteRepository

__all__ = ["PostgresRepository", "PgRow"]

# Стабильный ключ advisory-лока: (класс, номер). Значения фиксированы
# константами, чтобы все писатели (процессы/узлы) блокировались на одном
# ресурсе. 0x54545243 = "TTRC".
_ADVISORY_LOCK_KEY_1 = 0x54545243
_ADVISORY_LOCK_KEY_2 = 1

_ADVISORY_LOCK_SQL = "SELECT pg_advisory_xact_lock(?, ?)"

_POSITIONAL_RE = re.compile(r"\?")
_NAMED_RE = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")

_BACKUP_TABLES: tuple[str, ...] = (
    "work_intervals",
    "calendar_overrides",
    "idempotency_keys",
    "audit_events",
    "app_defaults",
    "schema_migrations",
)


def _convert_sql(sql: str) -> str:
    """SQLite-плейсхолдеры -> psycopg-плейсхолдеры.

    ``?`` -> ``%s``; ``:name`` -> ``%(name)s``. Касты ``::`` не трогаются
    (негативный lookahead по идентификатору не даёт сработать на втором
    двоеточии).
    """
    converted = _POSITIONAL_RE.sub("%s", sql)
    converted = _NAMED_RE.sub(r"%(\1)s", converted)
    return converted


class PgRow:
    """Строка результата: поддержка int- и str-индексации, keys(), dict(row)."""

    __slots__ = ("_columns", "_values")

    def __init__(self, columns: list[str], values: tuple[Any, ...]) -> None:
        self._columns = list(columns)
        self._values = tuple(values)

    def keys(self) -> list[str]:
        return list(self._columns)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        try:
            return self._values[self._columns.index(key)]
        except ValueError:
            raise KeyError(key) from None

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self._columns

    def __iter__(self) -> Iterator[str]:
        return iter(self._columns)

    def __len__(self) -> int:
        return len(self._columns)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, PgRow):
            return self._columns == other._columns and self._values == other._values
        if isinstance(other, dict):
            return dict(self) == other
        return NotImplemented

    def __repr__(self) -> str:  # pragma: no cover - диагностика
        return f"PgRow({dict(self)!r})"


class _PgCursor:
    """Обёртка курсора psycopg: PgRow-строки, rowcount, стабильный lastrowid=None."""

    def __init__(self, raw: Any, columns: list[str] | None) -> None:
        self._raw = raw
        self._columns = columns
        # lastrowid в PostgreSQL отсутствует; вставки с RETURNING
        # обрабатываются переопределёнными методами репозитория.
        self.lastrowid: int | None = None

    @property
    def rowcount(self) -> int:
        return self._raw.rowcount

    @property
    def description(self) -> Any:
        return self._raw.description

    def _wrap(self, row: Any) -> PgRow | None:
        if row is None:
            return None
        if self._columns is None:
            raise RuntimeError("Нет описания колонок для строки результата")
        return PgRow(self._columns, tuple(row))

    def fetchone(self) -> PgRow | None:
        return self._wrap(self._raw.fetchone())

    def fetchall(self) -> list[PgRow]:
        if self._columns is None:
            return []
        return [self._wrap(row) for row in self._raw.fetchall()]

    def __iter__(self) -> Iterator[PgRow]:
        return iter(self.fetchall())


class _PgConnectionAdapter:
    """Адаптер соединения psycopg под интерфейс ``conn.execute(sql, params)``.

    Преобразует плейсхолдеры и отслеживает состояние транзакции явно
    (только этот адаптер выпускает BEGIN/COMMIT/ROLLBACK).
    """

    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self.in_transaction = False

    def execute(self, sql: str, params: Any = None) -> _PgCursor:
        converted = _convert_sql(sql)
        raw = self._raw.execute(converted, params)
        columns = [col.name for col in raw.description] if raw.description is not None else None
        command = sql.lstrip()[:6].upper()
        if command.startswith("BEGIN"):
            self.in_transaction = True
        elif command.startswith("COMMIT") or command.startswith("ROLLBACK"):
            self.in_transaction = False
        return _PgCursor(raw, columns)

    def close(self) -> None:
        self._raw.close()


# --------------------------------------------------------------- PG-схема
# PG-версии миграций 1..5: те же таблицы, индексы и ограничения, что в
# SQLite (repository._MIGRATIONS), но с PG-типами. История версий и состав
# изменений совпадают, чтобы schema_migrations содержал [1..5].

_PG_MIGRATION_1: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS work_intervals (
        id          BIGSERIAL PRIMARY KEY,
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
)

_PG_MIGRATION_3: tuple[str, ...] = (
    "ALTER TABLE work_intervals ADD COLUMN comment TEXT",
)

_APPEND_ONLY_FUNCTION = """
CREATE OR REPLACE FUNCTION audit_events_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only';
END;
$$ LANGUAGE plpgsql
"""

_PG_MIGRATION_4: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        event_id         BIGSERIAL PRIMARY KEY,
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
    _APPEND_ONLY_FUNCTION,
    """
    CREATE TRIGGER audit_events_no_update
    BEFORE UPDATE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_block_mutation()
    """,
    """
    CREATE TRIGGER audit_events_no_delete
    BEFORE DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_block_mutation()
    """,
)

_PG_MIGRATION_5_STATEMENTS: tuple[str, ...] = (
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
)

# NOT NULL применимы только после backfill; аудит остаётся nullable
# (legacy-события без установки не апдейтятся — append-only).
_PG_MIGRATION_5_NOT_NULL: tuple[str, ...] = (
    "ALTER TABLE work_intervals ALTER COLUMN installation_id SET NOT NULL",
    "ALTER TABLE idempotency_keys ALTER COLUMN installation_id SET NOT NULL",
)


class PostgresRepository(SQLiteRepository):
    backend_name = "postgresql"

    """PostgreSQL-реализация контракта SQLiteRepository.

    ``SQLiteRepository`` остаётся источником истины по поведению: методы
    get/list/update/delete, calendar, настройки и идемпотентность наследуются
    и работают поверх того же SQL через адаптер плейсхолдеров. Переопределены
    только инициализация, миграции, транзакции, бэкап и вставки, которым
    нужен сгенерированный id.

    Несовместимости, о которых нужно знать явно:

    - ``db_path`` не используется; DSN — первый аргумент. Секреты DSN не
      логируются и не попадают в бэкапы.
    - PostgreSQL не поддерживает ``BEGIN IMMEDIATE``: сериализация писателей
      достигается ``pg_advisory_xact_lock`` (стабильный ключ namespace).
    - ``lastrowid`` недоступен; используйте возвращаемые модели.
    """

    def __init__(
        self,
        dsn: str | dict[str, Any] | None = None,
        now: Callable[[], datetime] = moscow_now,
        *,
        backup_dir: Path | str | None = None,
        installation_id: str | None = None,
        connection_for_test: Any | None = None,
        **dsn_kwargs: Any,
    ) -> None:
        # resolve_installation_id (fallback SQLite-логики) не используется:
        # без файла установки требуем явный installation_id, иначе None и
        # операции установки невозможны до его задания.
        self._dsn: str | dict[str, Any] | None = dsn if dsn is not None else (dsn_kwargs or None)
        self._dsn_kwargs: dict[str, Any] = {}
        if isinstance(dsn, str) and dsn_kwargs:
            self._dsn_kwargs = dict(dsn_kwargs)
        self._backup_dir = (
            Path(backup_dir)
            if backup_dir is not None
            else Path(os.environ.get("TIME_TRACKER_PG_BACKUP_DIR", "./data"))
        )
        self._now = now
        self._lock = threading.RLock()
        self._conn: Any = None
        self._tx_depth = 0
        self._installation_id = installation_id
        self._preconnected: Any = connection_for_test

    # ------------------------------------------------------------------ init

    def initialize(self) -> None:
        if self._conn is not None:
            return
        if self._preconnected is not None:
            self._conn = _PgConnectionAdapter(self._preconnected)
        else:
            if self._dsn is None:
                raise ValueError("PostgresRepository: DSN не задан")
            import psycopg

            try:
                raw = psycopg.connect(self._dsn, autocommit=True, **self._dsn_kwargs)
            except Exception:
                # DSN/параметры подключения никогда не выводим.
                raise RuntimeError("Не удалось подключиться к PostgreSQL (детали скрыты)") from None
            self._conn = _PgConnectionAdapter(raw)
        had_data = self._has_existing_data()
        self._migrate(had_data)

    def _has_existing_data(self) -> bool:
        row = self._connection.execute(
            "SELECT to_regclass('public.schema_migrations') IS NOT NULL AS present"
        ).fetchone()
        if row is not None and bool(row["present"]):
            return True
        for table in _BACKUP_TABLES:
            row = self._connection.execute(
                f"SELECT to_regclass('public.{table}') IS NOT NULL AS present"
            ).fetchone()
            if row is not None and bool(row["present"]):
                return True
        return False

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._tx_depth = 0

    @property
    def _connection(self) -> _PgConnectionAdapter:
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

    def _migration_statements(self, version: int) -> tuple[str, ...]:
        if version == 1:
            return _PG_MIGRATION_1
        if version == 2:
            # app_defaults из settings_storage (SQLite-совместимый DDL) —
            # тот же источник истины, что и в SQLite-версии.
            return settings_storage.migration_2_statements()
        if version == 3:
            return _PG_MIGRATION_3
        if version == 4:
            return _PG_MIGRATION_4
        if version == 5:
            return _PG_MIGRATION_5_STATEMENTS
        raise RuntimeError(f"Неизвестная миграция {version}")

    def _migrate(self, had_data: bool) -> None:
        applied_versions = self._applied_versions()
        pending = [v for v in sorted(self._pg_migrations()) if v not in applied_versions]
        if not pending:
            return
        if had_data:
            # SQLite BackupManager не вызывается: снимок — JSON-бэкап.
            self.create_backup(reason="pre-migration")
        with self.write_transaction():
            for version in pending:
                if version > 1 and version - 1 not in applied_versions:
                    break
                for statement in self._migration_statements(version):
                    self._connection.execute(statement)
                if version == 5:
                    self._apply_v5_backfill()
                self._connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, format_moscow(self._now())),
                )
                applied_versions.add(version)

    def _pg_migrations(self) -> tuple[int, ...]:
        return (1, 2, 3, 4, 5)

    def _apply_v5_backfill(self) -> None:
        # Все существующие интервалы принадлежат первой установке; ключи
        # идемпотентности получают namespace-префикс для безопасного replay.
        # Аудит не апдейтится (append-only, legacy-события остаются без
        # installation_id — читаются как «установка неизвестна»).
        if self._installation_id is None:
            raise RuntimeError(
                "Миграция v5 требует installation_id для backfill существующих данных"
            )
        self._connection.execute(
            "UPDATE work_intervals SET installation_id = ? WHERE installation_id IS NULL",
            (self._installation_id,),
        )
        self._connection.execute(
            "UPDATE idempotency_keys SET key = ? || key, installation_id = ? "
            "WHERE installation_id IS NULL",
            (self._installation_id + ":", self._installation_id),
        )
        for statement in _PG_MIGRATION_5_NOT_NULL:
            self._connection.execute(statement)

    # ----------------------------------------------------------- transactions

    @contextmanager
    def write_transaction(self) -> Iterator[_PgConnectionAdapter]:
        """Пишущая транзакция: BEGIN + advisory-lock, вложенность через счётчик.

        Вложенный вызов не начинает новую транзакцию и не завершает внешнюю;
        откат выполняет владелец внешней транзакции. Advisory xact-lock
        сериализует писателей между процессами (аналог ``BEGIN IMMEDIATE``),
        поэтому вычисление ``last event id + 1`` в аудите не может разорвать
        цепочку HMAC при многопользовательской записи.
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
                conn.execute("BEGIN")
                conn.execute(_ADVISORY_LOCK_SQL, (_ADVISORY_LOCK_KEY_1, _ADVISORY_LOCK_KEY_2))
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                finally:
                    self._tx_depth = 0
                raise
            else:
                self._tx_depth = 0

    # -------------------------------------------------------------- intervals

    def _insert_interval(self, sql: str, params: tuple[Any, ...]) -> int:
        """INSERT ... RETURNING id; замена cursor.lastrowid для PostgreSQL."""
        cursor = self._connection.execute(sql + " RETURNING id", params)
        row = cursor.fetchone()
        if row is None or row["id"] is None:
            raise RuntimeError("INSERT не вернул id (RETURNING пуст)")
        return int(row["id"])

    def start_interval(self, start_at: datetime, created_at: datetime) -> WorkInterval:
        start_at = require_moscow_datetime(start_at)
        created_at = require_moscow_datetime(created_at)
        self._check_not_future(start_at, field_name="start_at")
        with self.write_transaction():
            self._ensure_no_active()
            conflicts = self._overlap_conflicts(start_at, None)
            if conflicts:
                self._raise_overlap(conflicts)
            new_id = self._insert_interval(
                "INSERT INTO work_intervals "
                "(installation_id, start_at, end_at, created_at, updated_at, version, deleted_at) "
                "VALUES (?, ?, NULL, ?, ?, 1, NULL)",
                (
                    self.current_installation_id(),
                    format_moscow(start_at),
                    format_moscow(created_at),
                    format_moscow(created_at),
                ),
            )
            return self.get_interval(new_id)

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
            new_id = self._insert_interval(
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
            return self.get_interval(new_id)

    # ------------------------------------------------------------------ backup

    def create_backup(self, *, reason: str = "manual") -> Path:
        """Локальный JSON.GZ-снимок таблиц и schema_migrations под backup_dir.

        Согласованность — через REPEATABLE READ read-транзакцию. Файл никогда
        не перезаписывается; режим 600 — best effort. Секреты DSN в снимок
        не попадают (только строки таблиц БД).
        """
        del reason  # совместимость сигнатуры BackupManager.create_backup
        with self._lock:
            snapshot: dict[str, Any] = {
                "format": "time-tracker-postgres-backup",
                "created_at": format_moscow(self._now()),
                "installation_id": self._installation_id,
                "schema_migrations": [],
                "tables": {},
            }
            self._connection.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
            try:
                snapshot["schema_migrations"] = [
                    dict(row)
                    for row in self._connection.execute(
                        "SELECT * FROM schema_migrations ORDER BY version ASC"
                    ).fetchall()
                ]
                for table in _BACKUP_TABLES:
                    row = self._connection.execute(
                        f"SELECT to_regclass('public.{table}') AS present"
                    ).fetchone()
                    if row is None or row["present"] is None:
                        continue
                    snapshot["tables"][table] = [
                        dict(row)
                        for row in self._connection.execute(
                            f"SELECT * FROM {table}"
                        ).fetchall()
                    ]
            finally:
                if self._connection.in_transaction:
                    self._connection.execute("COMMIT")
            return self._write_backup_file(snapshot)

    def _write_backup_file(self, snapshot: dict[str, Any]) -> Path:
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = self._now().strftime("%Y%m%d-%H%M%S")
        candidate = self._backup_dir / f"time-tracker-pg-{stamp}.json.gz"
        counter = 1
        while candidate.exists():
            candidate = self._backup_dir / f"time-tracker-pg-{stamp}_{counter:02d}.json.gz"
            counter += 1
        payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        descriptor = os.open(candidate, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as raw_handle:
                with gzip.GzipFile(fileobj=raw_handle, mode="wb") as handle:
                    handle.write(payload)
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
        try:
            os.chmod(candidate, 0o600)
        except OSError:
            pass  # best effort (Windows/POSIX различия)
        return candidate
