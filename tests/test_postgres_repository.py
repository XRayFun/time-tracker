"""Unit-тесты PostgresRepository на fake-драйвере (без реального PostgreSQL).

Проверяются: конвертация SQL (?/:field), транзакции с advisory-lock и
вложенностью, RETURNING вместо lastrowid, DDL миграций v1..5 с backfill
v5, scope установки (request context / fallback), аудит-цепочка под
локом, JSON.GZ-бэкап. Интеграционный тест — только с реальным DSN через
TEST_TIME_TRACKER_PG_DSN (значение не выводится).
"""

from __future__ import annotations

import gzip
import json
import os
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from time_tracker.storage.audit import AuditInput, AuditTrail
from time_tracker.storage.identity import installation_context
from time_tracker.storage.postgres import PgRow, PostgresRepository, _convert_sql

_MOSCOW = ZoneInfo("Europe/Moscow")
_INSTALLATION = "11111111-2222-3333-4444-555555555555"
_OTHER_INSTALLATION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _now() -> datetime:
    return datetime(2026, 12, 11, 12, 0, 0, tzinfo=_MOSCOW)


# ------------------------------------------------------------------ fake DB


class FakeCursor:
    def __init__(
        self, description: list[str] | None = None, rows: list[tuple] | None = None
    ) -> None:
        self.description = (
            [type("Col", (), {"name": name})() for name in description]
            if description
            else None
        )
        self._rows = rows or []
        self.rowcount = len(self._rows)
        self._index = 0

    def fetchone(self) -> tuple | None:
        if self._index < len(self._rows):
            row = self._rows[self._index]
            self._index += 1
            return row
        return None

    def fetchall(self) -> list[tuple]:
        rows = self._rows[self._index:]
        self._index = len(self._rows)
        return rows


class FakeConnection:
    """Fake psycopg-соединение: обработчики по подстроке SQL + журнал вызовов."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.handlers: list[tuple[str, Callable[[str, Any], FakeCursor]]] = []
        self.closed = False

    def on(self, pattern: str, handler: Callable[[str, Any], FakeCursor]) -> None:
        self.handlers.append((pattern, handler))

    def on_rows(
        self, pattern: str, description: list[str], rows: list[tuple]
    ) -> None:
        def handler(sql: str, params: Any) -> FakeCursor:
            return FakeCursor(description, rows)

        self.on(pattern, handler)

    def execute(self, sql: str, params: Any = None) -> FakeCursor:
        self.calls.append((sql, params))
        for pattern, handler in self.handlers:
            if pattern in sql:
                cursor = handler(sql, params)
                if cursor is not None:
                    return cursor
        return FakeCursor()

    def close(self) -> None:
        self.closed = True

    def statements(self) -> list[str]:
        return [sql for sql, _ in self.calls]


def register_fresh_db(
    connection: FakeConnection, applied: set[int] = frozenset(), existing: bool = False
) -> None:
    """Сценарии чтения схемы/миграций: applied-версии и наличие таблиц."""
    connection.on_rows(
        "SELECT version FROM schema_migrations",
        ["version"],
        [(v,) for v in sorted(applied)],
    )
    present = ("schema_migrations",) if existing else (None,)
    for table in (
        "schema_migrations",
        "work_intervals",
        "idempotency_keys",
        "audit_events",
        "calendar_overrides",
        "app_defaults",
    ):
        connection.on_rows(
            f"to_regclass('public.{table}')", ["present"], [present]
        )


def make_repo(
    tmp_path,
    applied: set[int] = frozenset(),
    existing: bool = False,
    initialize: bool = True,
) -> tuple[PostgresRepository, FakeConnection]:
    connection = FakeConnection()
    register_fresh_db(connection, applied=applied, existing=existing)
    repo = PostgresRepository(
        connection_for_test=connection,
        backup_dir=tmp_path / "backups",
        installation_id=_INSTALLATION,
        now=_now,
    )
    if initialize:
        repo.initialize()
    return repo, connection


# ------------------------------------------------------------- SQL conversion


class TestSqlConversion:
    def test_positional(self) -> None:
        assert _convert_sql("SELECT * FROM t WHERE id = ? AND a = ?") == (
            "SELECT * FROM t WHERE id = %s AND a = %s"
        )

    def test_named(self) -> None:
        assert _convert_sql("INSERT INTO t VALUES (:actor, :path, :entry_hash)") == (
            "INSERT INTO t VALUES (%(actor)s, %(path)s, %(entry_hash)s)"
        )

    def test_postgres_cast_preserved(self) -> None:
        sql = "SELECT COALESCE(x, '')::text, x::int FROM t WHERE y = ?"
        assert _convert_sql(sql) == (
            "SELECT COALESCE(x, '')::text, x::int FROM t WHERE y = %s"
        )

    def test_named_injection_shape_fixed(self) -> None:
        # Все операции идут через API репозитория: конвертация детерминирована
        # и не допускает расширения SQL.
        assert _convert_sql("SELECT :a") == "SELECT %(a)s"


# ---------------------------------------------------------------- transactions


class TestTransactions:
    def test_begin_advisory_commit_order(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        base = len(connection.calls)
        with repo.write_transaction():
            pass
        statements = connection.statements()[base:]
        assert statements[0] == "BEGIN"
        assert "pg_advisory_xact_lock" in statements[1]
        assert statements[-1] == "COMMIT"
        # PostgreSQL-реализация: BEGIN IMMEDIATE отсутствует
        assert not any("IMMEDIATE" in s for s in statements)

    def test_nested_transaction_no_new_begin(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        base = len(connection.calls)
        with repo.write_transaction():
            with repo.write_transaction():
                with repo.write_transaction():
                    pass
        statements = connection.statements()[base:]
        assert statements.count("BEGIN") == 1
        assert statements.count("COMMIT") == 1

    def test_rollback_on_error(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        with pytest.raises(ValueError):
            with repo.write_transaction():
                raise ValueError("boom")
        statements = connection.statements()
        assert "ROLLBACK" in statements
        # повторная транзакция работает после отката
        with repo.write_transaction():
            pass
        assert connection.statements().count("BEGIN") == 3  # initialize + 2

    def test_nested_error_propagates_owner_rolls_back(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        with pytest.raises(RuntimeError):
            with repo.write_transaction():
                with repo.write_transaction():
                    raise RuntimeError("inner")
        assert "ROLLBACK" in connection.statements()


# ------------------------------------------------------- lastrowid / RETURNING


_INTERVAL_ROW_DESCRIPTION = [
    "id", "start_at", "end_at", "created_at", "updated_at",
    "version", "deleted_at", "comment", "installation_id",
]


def _interval_row(new_id: int, installation: str, end_at: str | None) -> tuple:
    return (
        new_id,
        "2026-12-11T10:00:00+03:00",
        end_at,
        "2026-12-11T10:00:00+03:00",
        "2026-12-11T10:00:00+03:00",
        1,
        None,
        None,
        installation,
    )


class TestReturning:
    def _setup_insert_and_get(self, connection: FakeConnection, new_id: int) -> None:
        def insert_handler(sql: str, params: Any) -> FakeCursor:
            assert "RETURNING id" in sql
            return FakeCursor(["id"], [(new_id,)])

        connection.on("INSERT INTO work_intervals", insert_handler)
        connection.on_rows(
            "SELECT * FROM work_intervals WHERE id = %s",
            _INTERVAL_ROW_DESCRIPTION,
            [_interval_row(new_id, _INSTALLATION, "2026-12-11T11:00:00+03:00")],
        )
        connection.on_rows("deleted_at IS NULL AND id != %s", ["id"], [])

    def test_start_interval_uses_returning(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        self._setup_insert_and_get(connection, 42)
        with installation_context(_OTHER_INSTALLATION):
            interval = repo.start_interval(_now(), _now())
        assert interval.id == 42
        insert_sqls = [
            s for s in connection.statements() if "INSERT INTO work_intervals" in s
        ]
        assert insert_sqls and all(s.endswith("RETURNING id") for s in insert_sqls)
        # параметры содержат installation_id из request context
        insert_params = next(
            p for s, p in connection.calls if "INSERT INTO work_intervals" in s
        )
        assert insert_params[0] == _OTHER_INSTALLATION

    def test_create_interval_uses_returning(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        self._setup_insert_and_get(connection, 7)
        start = datetime(2026, 12, 11, 10, 0, 0, tzinfo=_MOSCOW)
        end = datetime(2026, 12, 11, 11, 0, 0, tzinfo=_MOSCOW)
        interval = repo.create_interval(start, end, start)
        assert interval.id == 7
        insert_params = next(
            p for s, p in connection.calls if "INSERT INTO work_intervals" in s
        )
        assert insert_params[0] == _INSTALLATION

    def test_start_interval_without_installation_fails(self, tmp_path) -> None:
        connection = FakeConnection()
        repo = PostgresRepository(
            connection_for_test=connection,
            backup_dir=None,
            installation_id=None,
            now=_now,
        )
        with installation_context(None):
            with pytest.raises(RuntimeError):
                repo.start_interval(_now(), _now())


# -------------------------------------------------------------------- migrations


class TestMigrations:
    def test_fresh_initialize_applies_v1_to_v5(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        applied = [
            p[0]
            for s, p in connection.calls
            if "INSERT INTO schema_migrations" in s and isinstance(p, tuple)
        ]
        assert applied == [1, 2, 3, 4, 5]

    def test_v5_backfill_owner_and_namespace(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        updates = [
            (s, p)
            for s, p in connection.calls
            if s.startswith("UPDATE") and isinstance(p, tuple)
        ]
        # work_intervals owner
        assert any(
            "UPDATE work_intervals SET installation_id" in s and p[0] == _INSTALLATION
            for s, p in updates
        )
        statements = connection.statements()
        # namespace rename: key = '<uuid>:' || key
        rename = [s for s in statements if "SET key = " in s]
        assert len(rename) == 1
        # NOT NULL после backfill — только интервалы и ключи, не аудит
        not_null = [s for s in statements if "SET NOT NULL" in s]
        assert len(not_null) == 2
        assert all("audit_events" not in s for s in not_null)
        # аудит не апдейтится (append-only сохраняется)
        assert not any(
            s.startswith("UPDATE") and "audit_events" in s for s in statements
        )

    def test_v5_coalesce_partial_unique_index(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        statements = connection.statements()
        coalesce_index = [
            s
            for s in statements
            if "uq_one_active_interval" in s
            and "CREATE UNIQUE INDEX" in s
            and "COALESCE" in s
        ]
        assert len(coalesce_index) == 1
        assert "WHERE end_at IS NULL AND deleted_at IS NULL" in coalesce_index[0]

    def test_v4_append_only_trigger_plpgsql(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        statements = connection.statements()
        assert any("LANGUAGE plpgsql" in s and "RAISE EXCEPTION" in s for s in statements)
        assert any("BEFORE UPDATE ON audit_events" in s for s in statements)
        assert any("BEFORE DELETE ON audit_events" in s for s in statements)

    def test_v2_uses_settings_storage_statements(self, tmp_path) -> None:
        from time_tracker.storage import settings as settings_storage

        repo, connection = make_repo(tmp_path)
        statements = connection.statements()
        expected = settings_storage.migration_2_statements()[0]
        assert any("app_defaults" in s and s == expected for s in statements)

    def test_no_backup_manager_on_fresh(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        # нет обращения к SQLite BackupManager: никаких .db файлов
        assert not (tmp_path / "backups").exists() or not list(
            (tmp_path / "backups").glob("*.db")
        )

    def test_pre_migration_backup_created_for_existing_data(self, tmp_path) -> None:
        repo, connection = make_repo(
            tmp_path, applied={1, 2}, existing=True, initialize=False
        )
        # существующая БД: schema_migrations присутствует
        connection.handlers = [
            (pattern, handler)
            for pattern, handler in connection.handlers
            if "to_regclass" not in pattern
        ]
        connection.on_rows("to_regclass", ["present"], [("schema_migrations",)])
        repo.initialize()
        backups = list((tmp_path / "backups").glob("time-tracker-pg-*.json.gz"))
        assert len(backups) == 1

    def test_initialize_idempotent_and_dsn_required(self, tmp_path) -> None:
        connection = FakeConnection()
        repo = PostgresRepository(
            connection_for_test=connection,
            backup_dir=tmp_path,
            installation_id=_INSTALLATION,
            now=_now,
        )
        repo.initialize()
        repo.initialize()  # второй вызов — no-op
        with pytest.raises(ValueError):
            PostgresRepository(now=_now).initialize()


# ---------------------------------------------------------- installation scope


class TestInstallationScope:
    def test_request_context_overrides_fallback(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        connection.on_rows(
            "WHERE end_at IS NULL AND deleted_at IS NULL AND installation_id = %s",
            ["id"],
            [],
        )
        connection.on_rows("deleted_at IS NULL AND id != %s", ["id"], [])
        connection.on(
            "INSERT INTO work_intervals",
            lambda sql, params: FakeCursor(["id"], [(1,)]),
        )
        connection.on_rows(
            "SELECT * FROM work_intervals WHERE id = %s",
            _INTERVAL_ROW_DESCRIPTION,
            [_interval_row(1, _OTHER_INSTALLATION, None)],
        )
        assert repo.current_installation_id() == _INSTALLATION
        with installation_context(_OTHER_INSTALLATION):
            assert repo.current_installation_id() == _OTHER_INSTALLATION
            assert repo.idempotency_namespace("k1") == f"{_OTHER_INSTALLATION}:k1"
            repo.start_interval(_now(), _now())
        assert repo.idempotency_namespace("k1") == f"{_INSTALLATION}:k1"
        insert_params = next(
            p for s, p in connection.calls if "INSERT INTO work_intervals" in s
        )
        assert insert_params[0] == _OTHER_INSTALLATION


# ----------------------------------------------------------------------- audit


class TestAudit:
    def test_audit_append_serialized_by_advisory_lock(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        connection.on_rows(
            "FROM audit_events ORDER BY event_id DESC LIMIT 1",
            ["event_id", "entry_hash"],
            [],
        )
        trail = AuditTrail(repo, key=b"x" * 32, now=_now)
        with repo.write_transaction():
            first = trail.append(
                AuditInput(
                    actor="tester",
                    user_agent=None,
                    method="POST",
                    action="start",
                    path="/api/intervals/start",
                    entity_type="work_interval",
                    entity_id=None,
                    request_data={"a": 1},
                    response_status=200,
                    response_data=None,
                    outcome="SUCCESS",
                    request_hash="h1",
                )
            )
        assert first == 1
        statements = connection.statements()
        lock_index = next(
            i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s
        )
        audit_select_index = next(
            i for i, s in enumerate(statements) if "FROM audit_events" in s
        )
        assert lock_index < audit_select_index
        insert_sql, insert_params = next(
            (s, p) for s, p in connection.calls if "INSERT INTO audit_events" in s
        )
        # именованные параметры сконвертированы в psycopg-формат
        assert "%(event_id)s" in insert_sql
        assert isinstance(insert_params, dict)
        assert insert_params["event_id"] == 1
        assert insert_params["installation_id"] == _INSTALLATION

    def test_audit_chain_increment(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        state = {"calls": 0}

        def last_handler(sql: str, params: Any) -> FakeCursor:
            state["calls"] += 1
            if state["calls"] <= 1:
                return FakeCursor(["event_id", "entry_hash"], [])
            return FakeCursor(["event_id", "entry_hash"], [(5, "f" * 64)])

        connection.on("FROM audit_events ORDER BY event_id DESC", last_handler)
        trail = AuditTrail(repo, key=b"y" * 32, now=_now)
        with repo.write_transaction():
            assert trail.append(
                AuditInput(
                    actor="a",
                    user_agent=None,
                    method="GET",
                    action="list",
                    path="/api/intervals",
                    entity_type="work_interval",
                    entity_id=None,
                    request_data=None,
                    response_status=200,
                    response_data=None,
                    outcome="SUCCESS",
                    request_hash="h",
                )
            ) == 1
            second = trail.append(
                AuditInput(
                    actor="a",
                    user_agent=None,
                    method="GET",
                    action="list",
                    path="/api/intervals",
                    entity_type="work_interval",
                    entity_id=None,
                    request_data=None,
                    response_status=200,
                    response_data=None,
                    outcome="REPLAYED",
                    request_hash="h",
                )
            )
        assert second == 6  # last event id (5) + 1
        inserts = [p for s, p in connection.calls if "INSERT INTO audit_events" in s]
        assert inserts[1]["previous_hash"] == "f" * 64
        assert inserts[1]["event_id"] == 6


# ---------------------------------------------------------------------- backup


class TestBackup:
    def test_create_backup_json_gz(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path, initialize=False)
        register_fresh_db(connection, applied={1, 2, 3, 4, 5}, existing=True)
        repo.initialize()
        connection.handlers = [
            (pattern, handler)
            for pattern, handler in connection.handlers
            if "to_regclass" not in pattern
        ]
        connection.on_rows("to_regclass", ["present"], [("public.work_intervals",)])
        connection.on_rows(
            "SELECT * FROM schema_migrations ORDER BY version ASC",
            ["version", "applied_at"],
            [(1, "t"), (2, "t"), (3, "t"), (4, "t"), (5, "t")],
        )
        connection.on_rows(
            "SELECT * FROM work_intervals",
            ["id", "start_at"],
            [(1, "2026-12-11T10:00:00+03:00")],
        )
        target = repo.create_backup()
        assert target.exists()
        assert target.name.startswith("time-tracker-pg-")
        assert target.name.endswith(".json.gz")
        with gzip.open(target, "rt", encoding="utf-8") as handle:
            snapshot = json.load(handle)
        assert snapshot["format"] == "time-tracker-postgres-backup"
        assert [m["version"] for m in snapshot["schema_migrations"]] == [1, 2, 3, 4, 5]
        assert snapshot["tables"]["work_intervals"][0]["id"] == 1
        # секреты DSN в снимок не попадают
        assert "dsn" not in json.dumps(snapshot)

    def test_backup_no_sqlite_backup_manager(self, tmp_path) -> None:
        repo, connection = make_repo(tmp_path)
        connection.on_rows("to_regclass", ["present"], [(None,)])
        target = repo.create_backup()
        # пустой снапшот без таблиц — но файл создан, и это не .db
        assert target.suffix == ".gz"
        assert not list(tmp_path.glob("*.db"))


# ----------------------------------------------------------------- row wrapper


class TestPgRow:
    def test_indexing_and_dict(self) -> None:
        row = PgRow(["a", "b"], (1, "x"))
        assert row[0] == 1
        assert row["b"] == "x"
        assert row.keys() == ["a", "b"]
        assert dict(row) == {"a": 1, "b": "x"}
        assert row.get("missing") is None
        assert "a" in row
        assert "zz" not in row
        with pytest.raises(KeyError):
            row["missing"]


# ---------------------------------------------------------- integration (opt)


@pytest.mark.skipif(
    not os.environ.get("TEST_TIME_TRACKER_PG_DSN"),
    reason="Интеграционный тест: задайте TEST_TIME_TRACKER_PG_DSN (значение не выводится)",
)
class TestRealPostgresIntegration:
    """Опционально: только с реальным сервером. DSN читается из окружения
    и никогда не выводится в отчёте теста."""

    def _repo(self) -> PostgresRepository:
        return PostgresRepository(
            os.environ["TEST_TIME_TRACKER_PG_DSN"],
            installation_id=_INSTALLATION,
            backup_dir=None,
        )

    def test_initialize_and_crud(self) -> None:
        import uuid as uuid_module

        repo = self._repo()
        try:
            repo.initialize()
            with installation_context(str(uuid_module.uuid4())):
                interval = repo.start_interval(_now(), _now())
                assert interval.end_at is None
                stopped = repo.stop_interval(_now(), _now())
                assert stopped.end_at is not None
                rows, total = repo.list_intervals(month="2026-12")
                assert total >= 1
        finally:
            repo.close()
