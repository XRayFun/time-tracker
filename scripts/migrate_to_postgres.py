"""Миграция SQLite -> PostgreSQL для Time Tracker (одноразовый CLI).

Запуск:
    python scripts/migrate_to_postgres.py --source data/time-tracker.db [--apply]

Безопасность по умолчанию (без ``--apply``): read-only preflight — ни
записей схемы, ни записей данных; DSN не печатается никогда. ``--apply``
обязателен перед любыми записями. База/схема не создаются и не удаляются
вручную, таблицы не truncate'ятся и не перезаписываются: целевые бизнес
-таблицы должны быть полностью пусты, иначе миграция падает на preflight
(и повторно под advisory-локом в той же транзакции записи).

Целевой DSN берётся ТОЛЬКО из ``TIME_TRACKER_PG_DSN`` (или через
``target_factory``-инъекцию для тестов). Целевая схема — v5
(PostgresRepository.initialize()); бизнес-данные копируются с сохранением
id, времён, версий, комментариев, soft-удалений и тела ответов
идемпотентности; ``schema_migrations`` источника НЕ копируется (книжечная
таблица цели — её собственные даты применения, без дубликатов).

Преобразования источника:
- v5-источник: ``installation_id`` и ключи идемпотентности сохраняются
  как есть (никогда не префиксуются повторно);
- v4-источник (без колонки ``installation_id``): владелец рабочих
  интервалов и ключей идемпотентности = UUID из файла установки
  (``installation-id`` рядом с источником; реальный UUID пользователя,
  не генерируется заново), ключи идемпотентности получают namespace
  ``UUID:oldkey`` ровно один раз;
- аудит переносится с идентичными полями (legacy-строки могут иметь
  ``installation_id = NULL``), существующие HMAC не пересчитываются.

После переноса последовательности ``work_intervals``/``audit_events``
сбрасываются на MAX(id), чтобы следующие вставки не столкнулись с
импортированными id. Проверка HMAC-цепочки аудита — при доступном
``--audit-key-file`` (по умолчанию рядом с источником; ключ не выводится).

Коды выхода: 0 — успех; 1 — ошибка preflight/валидации; 2 — ошибка
переноса (транзакция откатится целиком, частичных импортов нет).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT / "src"))

from time_tracker.storage.audit import GENESIS_HASH, AuditTrail, _event_hash  # noqa: E402
from time_tracker.storage.identity import validate_installation_id  # noqa: E402

DSN_ENV_VAR = "TIME_TRACKER_PG_DSN"

SCHEMA_VERSION = 5

BUSINESS_TABLES: tuple[str, ...] = (
    "work_intervals",
    "calendar_overrides",
    "idempotency_keys",
    "audit_events",
    "app_defaults",
)

# Канонический набор колонок v5 на таблице (whitelist; произвольный SQL
# из источника не допускается).
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "work_intervals": (
        "id", "installation_id", "start_at", "end_at", "created_at",
        "updated_at", "version", "deleted_at", "comment",
    ),
    "calendar_overrides": ("date", "kind", "norm_minutes", "comment"),
    "idempotency_keys": (
        "key", "installation_id", "request_hash", "status",
        "response_body", "created_at",
    ),
    "audit_events": (
        "event_id", "occurred_at", "actor", "user_agent", "method",
        "action", "path", "entity_type", "entity_id", "request_json",
        "response_status", "response_json", "outcome", "error_code",
        "idempotency_key_hash", "request_hash", "previous_hash",
        "installation_id", "entry_hash",
    ),
    "app_defaults": ("id", "schedule_json", "version", "updated_at"),
}

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "work_intervals": ("id", "start_at", "created_at", "updated_at", "version"),
    "calendar_overrides": ("date", "kind", "norm_minutes"),
    "idempotency_keys": ("key", "request_hash", "status"),
    "audit_events": (
        "event_id", "occurred_at", "actor", "method", "action", "path",
        "entity_type", "response_status", "outcome", "request_hash",
        "previous_hash", "entry_hash",
    ),
    "app_defaults": ("id", "schedule_json", "version", "updated_at"),
}

SEQUENCE_TABLES: tuple[str, ...] = ("work_intervals", "audit_events")

EXIT_OK = 0
EXIT_PREFLIGHT = 1
EXIT_APPLY = 2


class MigrationError(Exception):
    def __init__(self, message: str, exit_code: int = EXIT_PREFLIGHT) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# ------------------------------------------------------------------ snapshot


@dataclass
class Snapshot:
    source_path: Path
    schema_version: int
    columns: dict[str, tuple[str, ...]]
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def counts(self) -> dict[str, int]:
        return {name: len(rows) for name, rows in self.tables.items()}

    def digest(self) -> str:
        material = {
            name: sorted(
                (json.dumps(row, sort_keys=True, default=str) for row in rows)
            )
            for name, rows in self.tables.items()
        }
        payload = json.dumps(material, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


def snapshot_source(db_path: Path) -> Snapshot:
    """Снимок источника одним read-соединением (read-only, без записей)."""
    resolved = Path(db_path).resolve()
    if not resolved.exists():
        raise MigrationError(f"Исходная БД не найдена: {resolved.name}")
    uri = "file:" + resolved.as_posix().replace("?", "%3f").replace("#", "%23") + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        raise MigrationError("Исходная БД недоступна для чтения") from None
    try:
        connection.execute("PRAGMA query_only = ON")
        existing = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        versions: list[int] = []
        if "schema_migrations" in existing:
            versions = [
                int(row[0])
                for row in connection.execute("SELECT version FROM schema_migrations")
            ]
        schema_version = max(versions) if versions else 0
        if schema_version > SCHEMA_VERSION:
            raise MigrationError(
                f"Схема источника v{schema_version} новее поддерживаемой "
                f"v{SCHEMA_VERSION}: понижение схемы цели недопустимо"
            )
        columns: dict[str, tuple[str, ...]] = {}
        tables: dict[str, list[dict[str, Any]]] = {}
        for table in BUSINESS_TABLES:
            if table not in existing:
                columns[table] = ()
                tables[table] = []
                continue
            info = connection.execute(f"PRAGMA table_info({table})").fetchall()
            names = tuple(str(row[1]) for row in info)
            unknown = set(names) - set(TABLE_COLUMNS[table])
            if unknown:
                raise MigrationError(
                    f"Таблица {table}: неизвестные колонки {sorted(unknown)}"
                )
            missing_required = [
                name for name in REQUIRED_COLUMNS[table] if name not in names
            ]
            if missing_required:
                raise MigrationError(
                    f"Таблица {table}: отсутствуют обязательные колонки "
                    f"{missing_required}"
                )
            columns[table] = names
            cursor = connection.execute(f"SELECT {', '.join(names)} FROM {table}")
            tables[table] = [
                {name: row[index] for index, name in enumerate(names)}
                for row in cursor.fetchall()
            ]
        return Snapshot(
            source_path=resolved,
            schema_version=schema_version,
            columns=columns,
            tables=tables,
        )
    finally:
        connection.close()


# -------------------------------------------------------------- installation


def resolve_installation_uuid(source: Path, explicit: Path | None) -> str:
    """UUID установки из файла; файл не создаётся и не перезаписывается."""
    path = explicit if explicit is not None else source.parent / "installation-id"
    if not path.exists():
        raise MigrationError(
            f"Файл установки не найден: {path.name} (рядом с источником); "
            "UUID должен быть реальным идентификатором пользователя, "
            "он не генерируется заново"
        )
    try:
        value = path.read_text(encoding="ascii").strip()
    except OSError:
        raise MigrationError("Файл установки не читается") from None
    try:
        return validate_installation_id(value)
    except ValueError:
        raise MigrationError("Файл установки повреждён: некорректный UUID") from None


# ---------------------------------------------------------------- transform


def transform_snapshot(snapshot: Snapshot, installation_id: str) -> dict[str, list[dict[str, Any]]]:
    """Источник -> строки целевой v5-схемы.

    v5: owner/ключи сохраняются; v4: owner/namespace добавляются один раз.
    Аудит остаётся с исходными подписанными полями (NULL installation_id
    допустим и не апдейтится — HMAC сохраняется).
    """
    result: dict[str, list[dict[str, Any]]] = {}
    for table in BUSINESS_TABLES:
        source_columns = snapshot.columns[table]
        has_installation = "installation_id" in source_columns
        rows: list[dict[str, Any]] = []
        for row in snapshot.tables[table]:
            transformed = dict(row)
            if table == "work_intervals" and not has_installation:
                transformed["installation_id"] = installation_id
            elif table == "idempotency_keys" and not has_installation:
                transformed["installation_id"] = installation_id
                transformed["key"] = f"{installation_id}:{transformed['key']}"
            elif table == "audit_events":
                transformed.setdefault("installation_id", None)
            for column in TABLE_COLUMNS[table]:
                transformed.setdefault(column, None)
            if set(transformed) - set(TABLE_COLUMNS[table]):
                raise MigrationError(f"Таблица {table}: лишние колонки после transform")
            rows.append(transformed)
        result[table] = rows
    return result


# --------------------------------------------------------------------- audit


def verify_audit_chain(rows: list[Any], key: bytes) -> dict[str, Any]:
    """Пересчёт HMAC-цепочки средствами AuditTrail (ключ не выводится)."""
    previous = GENESIS_HASH
    checked = 0
    ordered = sorted(rows, key=lambda row: int(row["event_id"]))
    for row in ordered:
        event_id = int(row["event_id"])
        if row["previous_hash"] != previous:
            return {
                "valid": False,
                "checked_events": checked,
                "last_event_id": event_id,
                "last_hash": None,
                "error": "Нарушена связь previous_hash",
            }
        expected = _event_hash(AuditTrail._signed_fields(row), key)
        if not hmac.compare_digest(expected, str(row["entry_hash"])):
            return {
                "valid": False,
                "checked_events": checked,
                "last_event_id": event_id,
                "last_hash": None,
                "error": "Не совпал HMAC записи",
            }
        previous = row["entry_hash"]
        checked += 1
    return {
        "valid": True,
        "checked_events": checked,
        "last_event_id": int(ordered[-1]["event_id"]) if ordered else None,
        "last_hash": previous if ordered else None,
        "error": None,
    }


# -------------------------------------------------------------- target probe


def probe_target_counts(factory: Callable[[bool, str], Any], installation_id: str) -> dict[str, Any]:
    """Read-only опрос цели: схема и счётчики бизнес-таблиц (без записей)."""
    return factory(False, installation_id).probe()


# ------------------------------------------------------------------- transfer


def _insert_sql(table: str, row: dict[str, Any]) -> tuple[str, list[Any]]:
    columns = [name for name in TABLE_COLUMNS[table] if name in row]
    placeholders = ", ".join(["?"] * len(columns))
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
    return sql, [row[name] for name in columns]


def apply_transfer(target: Any, tables: dict[str, list[dict[str, Any]]], audit_key: bytes | None) -> dict[str, Any]:
    """Перенос всех бизнес-таблиц в одной транзакции под advisory-локом.

    Повторная проверка пустоты цели в той же транзакции; любая ошибка —
    полный откат (частичных импортов нет). Последовательности сбрасываются
    после успешного COMMIT (setval в PostgreSQL нетранзакционен).
    """
    with target.write_transaction():
        for table in BUSINESS_TABLES:
            row = target._connection.execute(
                f"SELECT COUNT(*) AS total FROM {table}"
            ).fetchone()
            if row is None or int(row["total"]) != 0:
                raise MigrationError(
                    f"Целевая таблица {table} не пуста; перезапись запрещена",
                    exit_code=EXIT_APPLY,
                )
        for table in BUSINESS_TABLES:
            for row in tables[table]:
                sql, params = _insert_sql(table, row)
                target._connection.execute(sql, tuple(params))
        if audit_key is not None:
            audit_rows = target._connection.execute(
                "SELECT * FROM audit_events ORDER BY event_id ASC"
            ).fetchall()
            verdict = verify_audit_chain(audit_rows, audit_key)
            if not verdict["valid"]:
                raise MigrationError(
                    f"Целевая аудит-цепочка не прошла проверку: {verdict['error']}",
                    exit_code=EXIT_APPLY,
                )
    sequence_values: dict[str, int] = {}
    for table in SEQUENCE_TABLES:
        row = target._connection.execute(
            f"SELECT COALESCE(MAX(id), 0) AS max_id FROM {table}"
        ).fetchone()
        max_id = int(row["max_id"]) if row is not None else 0
        target._connection.execute(
            "SELECT setval(pg_get_serial_sequence(?, 'id'), GREATEST(?, 1), true)",
            (table, max_id),
        )
        sequence_values[table] = max_id
    target_counts = {}
    for table in BUSINESS_TABLES:
        row = target._connection.execute(
            f"SELECT COUNT(*) AS total FROM {table}"
        ).fetchone()
        target_counts[table] = int(row["total"]) if row is not None else 0
    return {"sequence_values": sequence_values, "target_counts": target_counts}


def _audit_rows_from(tables: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return tables["audit_events"]


# ----------------------------------------------------------------- factories


class _RealTargetProbe:
    """Read-only опрос реального PostgreSQL (DSN из окружения)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def probe(self) -> dict[str, Any]:
        import psycopg

        try:
            raw = psycopg.connect(self._dsn, autocommit=True)
        except Exception:
            raise MigrationError(
                "Целевой PostgreSQL недоступен (детали скрыты)"
            ) from None
        try:
            counts: dict[str, int] = {}
            for table in BUSINESS_TABLES:
                row = raw.execute(
                    "SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)
                ).fetchone()
                if not row[0]:
                    counts[table] = -1  # таблицы нет — новая схема
                    continue
                counts[table] = int(
                    raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
            row = raw.execute(
                "SELECT to_regclass('public.schema_migrations') IS NOT NULL"
            ).fetchone()
            versions: set[int] | None = None
            if row[0]:
                versions = {
                    int(item[0])
                    for item in raw.execute(
                        "SELECT version FROM schema_migrations"
                    ).fetchall()
                }
            return {"counts": counts, "schema_versions": versions}
        finally:
            raw.close()


class _RealTargetApply:
    """Цель под apply: PostgresRepository + initialize + перенос."""

    def __init__(self, dsn: str, installation_id: str) -> None:
        from time_tracker.storage.postgres import PostgresRepository

        self._repo = PostgresRepository(
            dsn, installation_id=installation_id, backup_dir=None
        )

    def initialize(self) -> None:
        self._repo.initialize()

    def write_transaction(self):  # type: ignore[no-untyped-def]
        return self._repo.write_transaction()

    @property
    def _connection(self):  # type: ignore[no-untyped-def]
        return self._repo._connection

    def close(self) -> None:
        self._repo.close()


def default_target_factory(apply: bool, installation_id: str) -> Any:
    """Фабрика цели по умолчанию: DSN только из окружения, без печати DSN."""
    dsn = os.environ.get(DSN_ENV_VAR, "").strip()
    if not dsn:
        raise MigrationError(
            f"Целевой DSN не задан: установите переменную {DSN_ENV_VAR}"
        )
    return _RealTargetProbe(dsn) if not apply else _RealTargetApply(dsn, installation_id)


# ------------------------------------------------------------------- preflight


def check_target_state(probe: dict[str, Any] | None) -> list[str]:
    """Сообщения о состоянии цели; непустые бизнес-таблицы — ошибка."""
    if probe is None:
        return ["Цель: не проверялась (DSN недоступен)"]
    counts = probe["counts"]
    versions = probe["schema_versions"]
    messages = ["Цель: известная схема" if versions == set(range(1, SCHEMA_VERSION + 1))
                else f"Цель: схема {'новая (не инициализирована)' if versions is None else sorted(versions)}"]
    problems = [
        f"{table} = {count}"
        for table, count in counts.items()
        if count not in (0, -1)
    ]
    if problems:
        raise MigrationError(
            "Целевая БД содержит данные (" + ", ".join(problems) + "); "
            "миграция в непустую цель запрещена, truncate не выполняется"
        )
    messages.append("Цель: бизнес-таблицы пусты")
    if versions is not None and versions != set(range(1, SCHEMA_VERSION + 1)):
        raise MigrationError(
            f"Целевая схема {sorted(versions)} не является полной v5"
        )
    return messages


# ----------------------------------------------------------------------- run


def read_audit_key(path: Path) -> bytes | None:
    """Прочитать production hex-файл или бинарный fixture без вывода ключа."""
    raw = path.read_bytes().strip()
    if not raw:
        return None
    try:
        return bytes.fromhex(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return raw


def run(
    source: Path,
    *,
    installation_id_file: Path | None = None,
    audit_key_file: Path | None = None,
    apply: bool = False,
    target_factory: Callable[[bool, str], Any] | None = None,
) -> tuple[int, list[str]]:
    """Выполнить preflight или apply; возвращает (exit_code, строки отчёта)."""
    lines: list[str] = []
    factory = target_factory or default_target_factory
    snapshot = snapshot_source(source)
    installation_id = resolve_installation_uuid(snapshot.source_path, installation_id_file)
    lines.append(
        f"Источник: схема v{snapshot.schema_version}, "
        f"sha256={snapshot.digest()[:16]}…"
    )
    for table, count in snapshot.counts().items():
        lines.append(f"Источник {table}: {count}")
    lines.append(f"Установка: {installation_id}")

    audit_key: bytes | None = None
    key_path = audit_key_file if audit_key_file is not None else source.parent / "audit-key"
    if key_path.exists():
        audit_key = read_audit_key(key_path)
        if audit_key:
            verdict = verify_audit_chain(_audit_rows_from(snapshot.tables), audit_key)
            if not verdict["valid"]:
                raise MigrationError(
                    f"Аудит источника не прошёл проверку: {verdict['error']}"
                )
            lines.append(
                f"Аудит источника: HMAC OK ({verdict['checked_events']} событий, "
                f"последний event_id={verdict['last_event_id']})"
            )
        else:
            lines.append("Аудит: файл ключа пуст, проверка HMAC пропущена")
    elif snapshot.counts()["audit_events"]:
        lines.append("Аудит: ключ не найден, проверка HMAC пропущена")

    probe: dict[str, Any] | None = None
    probe_error: str | None = None
    try:
        probe = probe_target_counts(factory, installation_id)
    except MigrationError as exc:
        if apply:
            raise
        probe_error = str(exc)
    if not apply:
        lines.append(probe_error or "Цель: опрошена (read-only)")
        lines.extend(check_target_state(probe))
    else:
        # Быстрый отказ до initialize/записей: непустая цель запрещена.
        lines.extend(check_target_state(probe))

    transformed = transform_snapshot(snapshot, installation_id)

    if not apply:
        lines.append("Preflight: записи не выполнялись (укажите --apply для переноса)")
        return EXIT_OK, lines

    target = factory(True, installation_id)
    try:
        target.initialize()
        versions = {
            int(row["version"])
            for row in target._connection.execute(
                "SELECT version FROM schema_migrations"
            ).fetchall()
        }
        if versions != set(range(1, SCHEMA_VERSION + 1)):
            raise MigrationError(
                f"Схема цели {sorted(versions)} не является полной v5",
                exit_code=EXIT_APPLY,
            )
        result = apply_transfer(target, transformed, audit_key)
    except MigrationError:
        raise
    except Exception as exc:
        # Только тип исключения: текст может содержать DSN.
        raise MigrationError(
            f"Ошибка переноса ({type(exc).__name__}): транзакция отменена, "
            "цель не изменена",
            exit_code=EXIT_APPLY,
        ) from None
    finally:
        try:
            target.close()
        except Exception:
            pass

    for table, count in snapshot.counts().items():
        target_count = result.get("target_counts", {}).get(table)
        lines.append(f"Перенесено {table}: {count}" + (f" / цель: {target_count}" if target_count is not None else ""))
    for table, max_id in result["sequence_values"].items():
        lines.append(f"Последовательность {table}: setval {max_id}")
    lines.append("Миграция завершена (--apply): схема v5, схема-миграции цели сохранены")
    return EXIT_OK, lines


# ------------------------------------------------------------------------ CLI


def default_source() -> Path:
    return _PROJECT_ROOT / "data" / "time-tracker.db"


def main(argv: list[str] | None = None) -> int:
    # Windows-консоли (cp1252) не хватает кириллицы: выводим в UTF-8.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(
        description="Миграция SQLite -> PostgreSQL (read-only preflight без --apply)"
    )
    parser.add_argument("--source", type=Path, default=default_source())
    parser.add_argument("--installation-id-file", type=Path, default=None)
    parser.add_argument("--audit-key-file", type=Path, default=None)
    parser.add_argument(
        "--apply", action="store_true",
        help="обязательно для записи схемы/данных в цель",
    )
    args = parser.parse_args(argv)
    try:
        code, lines = run(
            args.source,
            installation_id_file=args.installation_id_file,
            audit_key_file=args.audit_key_file,
            apply=args.apply,
        )
    except MigrationError as exc:
        print(f"ОШИБКА: {exc}")
        return exc.exit_code
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
