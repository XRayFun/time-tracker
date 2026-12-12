"""Тесты scripts/migrate_to_postgres.py на fake-PG цели (без сети/реальной БД).

Проверяются: read-only preflight (ни одной записи), отказ при непустой
цели (без truncate), базовый перенос v5 (сохранение id/owner/ключей,
сброс последовательностей, перенос аудита с проверкой HMAC-цепочки),
v4-источник (backfill owner, namespace ключей ровно один раз), повторный
apply в непустую цель запрещён.
"""

from __future__ import annotations

import importlib.util
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _PROJECT_ROOT / "scripts" / "migrate_to_postgres.py"

_spec = importlib.util.spec_from_file_location("migrate_to_postgres", _SCRIPT)
assert _spec is not None and _spec.loader is not None
mig = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("migrate_to_postgres", mig)
_spec.loader.exec_module(mig)

from time_tracker.domain.settings import DefaultSchedule  # noqa: E402
from time_tracker.storage.audit import AuditInput, AuditTrail, _event_hash  # noqa: E402
from time_tracker.storage.postgres import PostgresRepository  # noqa: E402
from time_tracker.storage.repository import SQLiteRepository  # noqa: E402

_MOSCOW = ZoneInfo("Europe/Moscow")
_UUID = "11111111-2222-3333-4444-555555555555"
_AUDIT_KEY = b"unit-test-audit-key-0123456789abcdef"


def _now() -> datetime:
    return datetime(2026, 12, 11, 12, 0, 0, tzinfo=_MOSCOW)


# ------------------------------------------------------------- fake PG target


class FakeCursor:
    def __init__(self, description: list[str] | None, rows: list[tuple]) -> None:
        self.description = (
            [type("Col", (), {"name": name})() for name in description]
            if description is not None
            else None
        )
        self._rows = rows
        self.rowcount = len(rows)

    def fetchone(self) -> tuple | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple]:
        return list(self._rows)


class FakePGConnection:
    """Минимальный stateful мок psycopg-соединения (пустая v5-цель)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.exists: set[str] = set()
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.schema_versions: list[int] = []
        self.setvals: list[tuple[str, int]] = []

    def execute(self, sql: str, params: Any = None) -> FakeCursor:
        self.calls.append((sql, params))
        if "CREATE TABLE" in sql:
            match = re.search(r"CREATE TABLE IF NOT EXISTS (\w+)", sql)
            if match:
                self.exists.add(match.group(1))
            return FakeCursor(None, [])
        if sql.startswith("INSERT INTO"):
            match = re.match(r"INSERT INTO (\w+) \(([^)]*)\) VALUES", sql)
            assert match is not None, sql
            table = match.group(1)
            columns = [name.strip() for name in match.group(2).split(",")]
            if table == "schema_migrations":
                self.schema_versions.append(int(params[0]))
            else:
                self.rows.setdefault(table, []).append(dict(zip(columns, params)))
            return FakeCursor(None, [])
        if "SELECT COUNT(*)" in sql:
            table = sql.split("FROM ", 1)[1].split()[0]
            total = len(self.rows.get(table, []))
            return FakeCursor(["total"], [(total,)])
        if "SELECT version FROM schema_migrations" in sql:
            return FakeCursor(
                ["version"], [(version,) for version in sorted(self.schema_versions)]
            )
        if "to_regclass" in sql:
            match = re.search(r"to_regclass\('public\.(\w+)'\)", sql)
            present = bool(match and match.group(1) in self.exists)
            return FakeCursor(["present"], [(present,)])
        if "ORDER BY event_id ASC" in sql:
            columns = list(mig.TABLE_COLUMNS["audit_events"])
            rows = [
                tuple(row.get(name) for name in columns)
                for row in sorted(
                    self.rows.get("audit_events", []),
                    key=lambda item: int(item["event_id"]),
                )
            ]
            return FakeCursor(columns, rows)
        if "COALESCE(MAX(id), 0)" in sql:
            table = sql.split("FROM ", 1)[1].split()[0]
            id_key = "event_id" if table == "audit_events" else "id"
            ids = [int(row[id_key]) for row in self.rows.get(table, [])]
            return FakeCursor(["max_id"], [(max(ids) if ids else 0,)])
        if "setval(pg_get_serial_sequence" in sql:
            self.setvals.append((str(params[0]), int(params[1])))
            return FakeCursor(["setval"], [(int(params[1]),)])
        return FakeCursor(None, [])

    def close(self) -> None:
        pass


class FakeProbe:
    def __init__(self, state: FakePGConnection) -> None:
        self._state = state

    def probe(self) -> dict[str, Any]:
        counts = {
            table: (len(self._state.rows.get(table, [])) if table in self._state.exists else -1)
            for table in mig.BUSINESS_TABLES
        }
        versions = set(self._state.schema_versions) or None
        return {"counts": counts, "schema_versions": versions}


class FakeApplyTarget:
    """PostgresRepository поверх FakePGConnection (initialize/tx/inserts)."""

    def __init__(self, connection: FakePGConnection, installation_id: str) -> None:
        self._repo = PostgresRepository(
            connection_for_test=connection,
            backup_dir=None,
            installation_id=installation_id,
            now=_now,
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


class FakeTargetFactory:
    def __init__(self, connection: FakePGConnection | None = None) -> None:
        self.connection = connection if connection is not None else FakePGConnection()
        self.apply_calls = 0
        self.probe_calls = 0

    def __call__(self, apply: bool, installation_id: str) -> Any:
        if not apply:
            self.probe_calls += 1
            return FakeProbe(self.connection)
        self.apply_calls += 1
        return FakeApplyTarget(self.connection, installation_id)


# --------------------------------------------------------------- fixtures


def make_v5_source(tmp_path: Path) -> Path:
    db_path = tmp_path / "time-tracker.db"
    repo = SQLiteRepository(
        db_path, now=_now, installation_id=_UUID
    )
    repo.initialize()
    start = datetime(2026, 12, 10, 9, 0, 0, tzinfo=_MOSCOW)
    end = datetime(2026, 12, 10, 17, 0, 0, tzinfo=_MOSCOW)
    repo.create_interval(start, end, start)
    from time_tracker.domain.models import CalendarOverride

    repo.put_override(CalendarOverride(date=__import__("datetime").date(2026, 12, 31), kind="DAY_OFF", norm_minutes=0, comment="holiday"))
    repo.run_idempotent("client-key-1", "hash-1", lambda: (200, {"ok": True}))
    repo.update_default_settings(DefaultSchedule.default(), 1)
    trail = AuditTrail(repo, key=_AUDIT_KEY, now=_now)
    with repo.write_transaction():
        trail.append(
            AuditInput(
                actor="user", user_agent="ua", method="POST", action="start",
                path="/api/intervals/start", entity_type="work_interval",
                entity_id="1", request_data={"a": 1}, response_status=200,
                response_data=None, outcome="SUCCESS", request_hash="h1",
            )
        )
        trail.append(
            AuditInput(
                actor="user", user_agent=None, method="GET", action="list",
                path="/api/intervals", entity_type="work_interval",
                entity_id=None, request_data=None, response_status=200,
                response_data=None, outcome="SUCCESS", request_hash="h2",
            )
        )
    repo.close()
    (tmp_path / "installation-id").write_text(_UUID + "\n", encoding="ascii")
    (tmp_path / "audit-key").write_bytes(_AUDIT_KEY)
    return db_path


def make_v4_source(tmp_path: Path) -> Path:
    db_path = tmp_path / "legacy" / "time-tracker.db"
    db_path.parent.mkdir(parents=True)
    connection = sqlite3.connect(db_path)
    connection.executescript(
        """
        CREATE TABLE work_intervals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, start_at TEXT NOT NULL,
            end_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
            deleted_at TEXT, comment TEXT);
        CREATE TABLE calendar_overrides (
            date TEXT PRIMARY KEY, kind TEXT NOT NULL, norm_minutes INTEGER NOT NULL,
            comment TEXT);
        CREATE TABLE idempotency_keys (
            key TEXT PRIMARY KEY, request_hash TEXT NOT NULL, status INTEGER NOT NULL,
            response_body TEXT, created_at TEXT NOT NULL);
        CREATE TABLE audit_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL,
            actor TEXT NOT NULL, user_agent TEXT, method TEXT NOT NULL,
            action TEXT NOT NULL, path TEXT NOT NULL, entity_type TEXT NOT NULL,
            entity_id TEXT, request_json TEXT, response_status INTEGER NOT NULL,
            response_json TEXT, outcome TEXT NOT NULL, error_code TEXT,
            idempotency_key_hash TEXT, request_hash TEXT NOT NULL,
            previous_hash TEXT NOT NULL, entry_hash TEXT NOT NULL UNIQUE);
        CREATE TABLE app_defaults (
            id INTEGER PRIMARY KEY CHECK (id = 1), schedule_json TEXT NOT NULL,
            version INTEGER NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations VALUES (1, 't'), (2, 't'), (3, 't'), (4, 't');
        """
    )
    connection.execute(
        "INSERT INTO work_intervals (id, start_at, end_at, created_at, updated_at, version) "
        "VALUES (5, '2026-12-01T09:00:00+03:00', '2026-12-01T18:00:00+03:00', "
        "'2026-12-01T09:00:00+03:00', '2026-12-01T09:00:00+03:00', 2)"
    )
    connection.execute(
        "INSERT INTO idempotency_keys (key, request_hash, status, created_at) "
        "VALUES ('legacy-key', 'rh', 201, '2026-12-01T09:00:00+03:00')"
    )
    # audit v4: подпись без installation_id (ключ отсутствует в signed fields)
    from time_tracker.storage.audit import GENESIS_HASH

    event = {
        "event_id": 1, "occurred_at": "2026-12-01T09:00:00+03:00", "actor": "u",
        "user_agent": None, "method": "POST", "action": "start", "path": "/p",
        "entity_type": "work_interval", "entity_id": None, "request_json": None,
        "response_status": 200, "response_json": None, "outcome": "SUCCESS",
        "error_code": None, "idempotency_key_hash": None, "request_hash": "h",
        "previous_hash": GENESIS_HASH,
    }
    entry_hash = _event_hash(event, _AUDIT_KEY)
    connection.execute(
        "INSERT INTO audit_events (event_id, occurred_at, actor, user_agent, method, action, "
        "path, entity_type, entity_id, request_json, response_status, response_json, outcome, "
        "error_code, idempotency_key_hash, request_hash, previous_hash, entry_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event["event_id"], event["occurred_at"], event["actor"], event["user_agent"],
            event["method"], event["action"], event["path"], event["entity_type"],
            event["entity_id"], event["request_json"], event["response_status"],
            event["response_json"], event["outcome"], event["error_code"],
            event["idempotency_key_hash"], event["request_hash"],
            event["previous_hash"], entry_hash,
        ),
    )
    connection.commit()
    connection.close()
    (db_path.parent / "installation-id").write_text(_UUID + "\n", encoding="ascii")
    (db_path.parent / "audit-key").write_bytes(_AUDIT_KEY)
    return db_path


# ------------------------------------------------------------------- tests


def test_preview_performs_no_writes(tmp_path) -> None:
    source = make_v5_source(tmp_path)
    factory = FakeTargetFactory()
    code, lines = mig.run(
        source, apply=False, target_factory=factory
    )
    assert code == mig.EXIT_OK
    assert factory.apply_calls == 0
    assert factory.probe_calls == 1
    # ни одной записи в цель
    writes = [s for s, _ in factory.connection.calls if s.startswith(("INSERT", "CREATE"))]
    assert writes == []
    assert any("записи не выполнялись" in line for line in lines)


def test_apply_rejects_existing_target(tmp_path) -> None:
    source = make_v5_source(tmp_path)
    connection = FakePGConnection()
    connection.exists.add("work_intervals")
    connection.rows["work_intervals"] = [{"id": 99}]
    factory = FakeTargetFactory(connection)
    with pytest.raises(mig.MigrationError) as excinfo:
        mig.run(source, apply=True, target_factory=factory)
    assert excinfo.value.exit_code == mig.EXIT_PREFLIGHT
    assert "содержит данные" in str(excinfo.value) and "запрещена" in str(excinfo.value)
    # записи не начинались (нет initialize/INSERT в цель)
    assert factory.apply_calls == 0


def test_basic_v5_migration(tmp_path) -> None:
    source = make_v5_source(tmp_path)
    factory = FakeTargetFactory()
    code, lines = mig.run(
        source, apply=True, target_factory=factory
    )
    assert code == mig.EXIT_OK
    state = factory.connection
    assert len(state.rows["work_intervals"]) == 1
    imported = state.rows["work_intervals"][0]
    assert imported["id"] == 1  # id сохранён
    assert imported["installation_id"] == _UUID  # v5 owner сохранён
    keys = [row["key"] for row in state.rows["idempotency_keys"]]
    assert keys == [f"{_UUID}:client-key-1"]  # namespace без двойного префикса
    assert state.rows["idempotency_keys"][0]["response_body"] is not None
    assert len(state.rows["calendar_overrides"]) == 1
    assert len(state.rows["app_defaults"]) == 1
    assert len(state.rows["audit_events"]) == 2
    # schema_migrations источника не скопированы: ровно 5 собственных
    assert sorted(state.schema_versions) == [1, 2, 3, 4, 5]
    # последовательности сброшены на MAX(id)
    assert ("work_intervals", 1) in state.setvals
    assert ("audit_events", 2) in state.setvals
    # аудит-цепочка цели валидна, последнее событие восстановимо
    target_rows = [
        {name: row.get(name) for name in mig.TABLE_COLUMNS["audit_events"]}
        for row in state.rows["audit_events"]
    ]
    verdict = mig.verify_audit_chain(target_rows, _AUDIT_KEY)
    assert verdict["valid"]
    assert verdict["last_event_id"] == 2
    assert verdict["last_hash"] is not None
    assert any("последний event_id=2" in line for line in lines)


def test_v4_source_backfill_and_namespace(tmp_path) -> None:
    source = make_v4_source(tmp_path)
    factory = FakeTargetFactory()
    code, lines = mig.run(
        source, apply=True, target_factory=factory, installation_id_file=source.parent / "installation-id"
    )
    assert code == mig.EXIT_OK
    state = factory.connection
    interval = state.rows["work_intervals"][0]
    assert interval["installation_id"] == _UUID  # owner из файла установки
    key_row = state.rows["idempotency_keys"][0]
    assert key_row["key"] == f"{_UUID}:legacy-key"  # префикс ровно один раз
    audit_row = state.rows["audit_events"][0]
    assert audit_row["installation_id"] is None  # legacy-аудит без owner
    # HMAC цели совпадает с исходной подписью (v4 без installation_id)
    target_rows = [
        {name: row.get(name) for name in mig.TABLE_COLUMNS["audit_events"]}
        for row in state.rows["audit_events"]
    ]
    verdict = mig.verify_audit_chain(target_rows, _AUDIT_KEY)
    assert verdict["valid"]
    assert verdict["last_event_id"] == 1
    assert ("work_intervals", 5) in state.setvals
    assert ("audit_events", 1) in state.setvals


def test_apply_twice_fails_without_truncate(tmp_path) -> None:
    source = make_v5_source(tmp_path)
    factory = FakeTargetFactory()
    code, _ = mig.run(source, apply=True, target_factory=factory)
    assert code == mig.EXIT_OK
    before = len(factory.connection.rows["work_intervals"])
    with pytest.raises(mig.MigrationError) as excinfo:
        mig.run(source, apply=True, target_factory=factory)
    assert excinfo.value.exit_code == mig.EXIT_PREFLIGHT
    after = len(factory.connection.rows["work_intervals"])
    assert before == after  # ничего не перезаписано и не удалено


def test_preflight_fails_on_corrupted_source_audit(tmp_path) -> None:
    source = make_v5_source(tmp_path)
    # портим entry_hash второй записи (append-only триггеры снимаем в тестовой БД)
    connection = sqlite3.connect(source)
    connection.executescript(
        "DROP TRIGGER IF EXISTS audit_events_no_update;"
        "UPDATE audit_events SET entry_hash = '0' WHERE event_id = 2;"
    )
    connection.commit()
    connection.close()
    factory = FakeTargetFactory()
    with pytest.raises(mig.MigrationError) as excinfo:
        mig.run(source, apply=False, target_factory=factory)
    assert "HMAC" in str(excinfo.value) or "аудит" in str(excinfo.value).lower()


def test_summary_never_contains_dsn(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(mig.DSN_ENV_VAR, "postgresql://secret:pw@host/db")
    source = make_v5_source(tmp_path)
    factory = FakeTargetFactory()
    code, lines = mig.run(source, apply=True, target_factory=factory)
    assert code == mig.EXIT_OK
    assert "secret" not in "\n".join(lines)
    assert "pw" not in "\n".join(lines)
