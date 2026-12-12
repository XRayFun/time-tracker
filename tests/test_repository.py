"""Тесты хранилища SQLiteRepository по TZ.md §8, §12, §15, §17.2."""

from __future__ import annotations

import sqlite3
import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from time_tracker.domain.errors import ConflictError, NotFoundError, ValidationError
from time_tracker.domain.models import CalendarOverride
from time_tracker.domain.time import format_moscow
from time_tracker.storage import repository as repository_module
from time_tracker.storage.repository import SQLiteRepository

MOSCOW = ZoneInfo("Europe/Moscow")
BASE = datetime(2027, 1, 5, 23, 0, 0, tzinfo=MOSCOW)


class MutableClock:
    def __init__(self, value: datetime = BASE) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def moscow(*args: int) -> datetime:
    return datetime(*args, tzinfo=MOSCOW)


def make_repo(tmp_path, clock: MutableClock | None = None) -> tuple[SQLiteRepository, MutableClock]:
    clock = clock or MutableClock()
    repo = SQLiteRepository(tmp_path / "time-tracker.db", now=clock)
    repo.initialize()
    return repo, clock


# --------------------------------------------------------------- базовый CRUD


def test_start_stop_roundtrip(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    active = repo.start_interval(moscow(2026, 12, 3, 9, 0, 0), BASE)
    assert active.id > 0
    assert active.end_at is None
    assert active.active
    assert repo.get_active_interval() is not None

    stopped = repo.stop_interval(moscow(2026, 12, 3, 12, 0, 0), BASE)
    assert stopped.end_at == moscow(2026, 12, 3, 12, 0, 0)
    assert stopped.version == 2
    assert repo.get_active_interval() is None
    repo.close()


def test_restart_preserves_active_interval(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    clock = MutableClock()
    repo = SQLiteRepository(db, now=clock)
    repo.initialize()
    started = repo.start_interval(moscow(2026, 12, 3, 9, 0, 0), BASE)
    repo.close()

    restored = SQLiteRepository(db, now=clock)
    restored.initialize()
    active = restored.get_active_interval()
    assert active is not None
    assert active.id == started.id
    assert active.start_at == moscow(2026, 12, 3, 9, 0, 0)
    restored.close()


def test_create_and_get_interval(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    created = repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    assert created.id > 0
    assert created.version == 1
    fetched = repo.get_interval(created.id)
    assert fetched.start_at == moscow(2026, 12, 3, 9, 0, 0)
    assert fetched.duration_seconds() == 3 * 3600
    repo.close()


def test_create_update_and_clear_comment(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    created = repo.create_interval(
        moscow(2026, 12, 3, 9, 0, 0),
        moscow(2026, 12, 3, 12, 0, 0),
        BASE,
        comment="Разработка",
    )
    assert created.comment == "Разработка"
    without_comment_change = repo.update_interval(
        created.id,
        start_at=created.start_at,
        end_at=created.end_at,
        expected_version=created.version,
        updated_at=BASE,
    )
    assert without_comment_change.comment == "Разработка"
    renamed = repo.update_interval(
        created.id,
        start_at=created.start_at,
        end_at=created.end_at,
        expected_version=without_comment_change.version,
        updated_at=BASE,
        comment="Новая задача",
    )
    assert renamed.comment == "Новая задача"
    cleared = repo.update_interval(
        created.id,
        start_at=created.start_at,
        end_at=created.end_at,
        expected_version=renamed.version,
        updated_at=BASE,
        comment=None,
    )
    assert cleared.comment is None
    repo.close()


def test_get_interval_not_found(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(NotFoundError) as exc:
        repo.get_interval(999)
    assert exc.value.code == "INTERVAL_NOT_FOUND"
    repo.close()


# --------------------------------------------------------------- валидация


def test_future_start_rejected(tmp_path) -> None:
    repo, clock = make_repo(tmp_path)
    with pytest.raises(ValidationError):
        repo.start_interval(BASE + timedelta(hours=1), BASE)
    with pytest.raises(ValidationError):
        repo.create_interval(BASE, BASE + timedelta(hours=1), BASE)
    clock.value = BASE + timedelta(hours=2)
    created = repo.create_interval(BASE, BASE + timedelta(hours=1), BASE)
    assert created.id > 0
    repo.close()


def test_end_not_after_start_rejected(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(ValidationError):
        repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 9, 0, 0), BASE)
    with pytest.raises(ValidationError):
        repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 8, 0, 0), BASE)
    repo.close()


def test_naive_and_wrong_offset_rejected(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(ValidationError):
        repo.start_interval(datetime(2026, 12, 3, 9, 0, 0), BASE)
    with pytest.raises(ValidationError):
        repo.start_interval(datetime(2026, 12, 3, 9, 0, 0, tzinfo=ZoneInfo("UTC")), BASE)
    repo.close()


# ------------------------------------------------- один активный и пересечения


def test_second_active_interval_conflict(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.start_interval(moscow(2026, 12, 3, 9, 0, 0), BASE)
    with pytest.raises(ConflictError) as exc:
        repo.start_interval(moscow(2026, 12, 3, 10, 0, 0), BASE)
    assert exc.value.code == "ACTIVE_INTERVAL_EXISTS"
    repo.close()


def test_stop_without_active_conflict(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(ConflictError) as exc:
        repo.stop_interval(BASE, BASE)
    assert exc.value.code == "NO_ACTIVE_INTERVAL"
    repo.close()


def test_overlapping_intervals_rejected(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    for start, end in [
        (moscow(2026, 12, 3, 11, 0, 0), moscow(2026, 12, 3, 13, 0, 0)),
        (moscow(2026, 12, 3, 8, 0, 0), moscow(2026, 12, 3, 9, 30, 0)),
        (moscow(2026, 12, 3, 10, 0, 0), moscow(2026, 12, 3, 11, 0, 0)),
        (moscow(2026, 12, 2, 0, 0, 0), moscow(2026, 12, 4, 0, 0, 0)),
    ]:
        with pytest.raises(ConflictError) as exc:
            repo.create_interval(start, end, BASE)
        assert exc.value.code == "INTERVAL_OVERLAP"
        assert exc.value.details["conflicting_interval_ids"]
    repo.close()


def test_adjacent_intervals_allowed(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    second = repo.create_interval(moscow(2026, 12, 3, 12, 0, 0), moscow(2026, 12, 3, 15, 0, 0), BASE)
    assert second.id > 0
    repo.close()


def test_stop_with_adjacent_earlier_interval(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    earlier = repo.create_interval(moscow(2026, 12, 3, 8, 0, 0), moscow(2026, 12, 3, 9, 0, 0), BASE)
    repo.start_interval(moscow(2026, 12, 3, 9, 0, 0), BASE)
    stopped = repo.stop_interval(moscow(2026, 12, 3, 12, 0, 0), BASE)
    assert stopped.version == 2
    assert stopped.end_at == moscow(2026, 12, 3, 12, 0, 0)
    assert repo.get_interval(earlier.id).end_at == moscow(2026, 12, 3, 9, 0, 0)
    repo.close()


def test_concurrent_start_creates_single_active(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    repos = []
    for _ in range(4):
        repo = SQLiteRepository(db, now=MutableClock())
        repo.initialize()
        repos.append(repo)

    results: list[int] = []
    errors: list[str] = []
    barrier = threading.Barrier(4)

    def worker(repo: SQLiteRepository) -> None:
        barrier.wait()
        try:
            interval = repo.start_interval(moscow(2026, 12, 3, 9, 0, 0), BASE)
            results.append(interval.id)
        except ConflictError as exc:
            errors.append(exc.code)

    threads = [threading.Thread(target=worker, args=(repo,)) for repo in repos]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 1
    assert sorted(errors) == ["ACTIVE_INTERVAL_EXISTS"] * 3
    for repo in repos:
        repo.close()


# ------------------------------------------------------ version и optimistic


def test_version_conflict(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    interval = repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    first = repo.update_interval(
        interval.id,
        start_at=moscow(2026, 12, 3, 9, 30, 0),
        end_at=None,
        expected_version=interval.version,
        updated_at=BASE,
    )
    assert first.version == 2
    assert first.start_at == moscow(2026, 12, 3, 9, 30, 0)

    with pytest.raises(ConflictError) as exc:
        repo.update_interval(
            interval.id,
            start_at=moscow(2026, 12, 3, 8, 0, 0),
            end_at=None,
            expected_version=interval.version,
            updated_at=BASE,
        )
    assert exc.value.code == "VERSION_CONFLICT"
    assert repo.get_interval(interval.id).start_at == moscow(2026, 12, 3, 9, 30, 0)
    repo.close()


# --------------------------------------------------------- мягкое удаление


def test_soft_delete_and_restore(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    interval = repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    deleted = repo.delete_interval(interval.id, BASE)
    assert deleted.deleted_at == BASE
    assert deleted.version == 2

    items, total = repo.list_intervals()
    assert (items, total) == ([], 0)

    items, total = repo.list_intervals(include_deleted=True)
    assert total == 1
    assert items[0].deleted_at is not None

    restored = repo.restore_interval(interval.id, BASE)
    assert restored.deleted_at is None
    assert restored.version == 3
    _, total = repo.list_intervals()
    assert total == 1
    repo.close()


def test_restore_rechecks_conflicts(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    first = repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    repo.delete_interval(first.id, BASE)
    second = repo.create_interval(moscow(2026, 12, 3, 10, 0, 0), moscow(2026, 12, 3, 13, 0, 0), BASE)
    assert second.id > 0

    with pytest.raises(ConflictError) as exc:
        repo.restore_interval(first.id, BASE)
    assert exc.value.code == "INTERVAL_OVERLAP"
    assert repo.get_interval(first.id).deleted_at is not None
    repo.close()


def test_restore_active_conflicts_with_existing_active(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    active = repo.start_interval(moscow(2026, 12, 3, 9, 0, 0), BASE)
    repo.delete_interval(active.id, BASE)
    repo.start_interval(moscow(2026, 12, 3, 10, 0, 0), BASE)
    with pytest.raises(ConflictError) as exc:
        repo.restore_interval(active.id, BASE)
    assert exc.value.code == "ACTIVE_INTERVAL_EXISTS"
    repo.close()


def test_double_delete_conflict(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    interval = repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    repo.delete_interval(interval.id, BASE)
    with pytest.raises(ConflictError) as exc:
        repo.delete_interval(interval.id, BASE)
    assert exc.value.code == "INTERVAL_ALREADY_DELETED"
    repo.close()


# ------------------------------------------------------------------- фильтры


def test_list_filters_month_range_active_pagination(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    # Интервал через границу месяца попадает в декабрьский фильтр.
    repo.create_interval(moscow(2026, 11, 30, 23, 0, 0), moscow(2026, 12, 1, 2, 0, 0), BASE)
    repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    repo.create_interval(moscow(2026, 12, 4, 9, 0, 0), moscow(2026, 12, 4, 12, 0, 0), BASE)
    repo.create_interval(moscow(2027, 1, 5, 9, 0, 0), moscow(2027, 1, 5, 12, 0, 0), BASE)
    repo.start_interval(moscow(2027, 1, 5, 13, 0, 0), BASE)

    items, total = repo.list_intervals(month="2026-12")
    assert total == 3
    assert {item.start_at.date() for item in items} == {
        date(2026, 11, 30),
        date(2026, 12, 3),
        date(2026, 12, 4),
    }

    items, total = repo.list_intervals(date_from=date(2026, 12, 3), date_to=date(2026, 12, 4))
    assert total == 2

    active_items, _ = repo.list_intervals(active=True)
    assert len(active_items) == 1
    assert active_items[0].end_at is None

    page1, total = repo.list_intervals(month="2026-12", limit=2, offset=0)
    page2, _ = repo.list_intervals(month="2026-12", limit=2, offset=2)
    assert len(page1) == 2 and len(page2) == 1 and total == 3
    assert page1[0].start_at >= page1[1].start_at

    crossed = repo.list_for_range(month="2026-12", date_from=date(2026, 11, 30), date_to=date(2026, 12, 1))
    assert len(crossed) == 1
    repo.close()


# ---------------------------------------------------------------- календарь


def test_calendar_overrides_crud_and_validation(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    day = date(2026, 12, 12)
    assert repo.get_override(day) is None

    put = repo.put_override(CalendarOverride(day, "WORKDAY", 480, "Рабочая суббота"))
    assert put == CalendarOverride(day, "WORKDAY", 480, "Рабочая суббота")
    assert repo.get_override(day) == put

    replaced = repo.put_override(CalendarOverride(day, "WORKDAY", 405, None))
    assert replaced.norm_minutes == 405

    assert repo.list_overrides(month="2026-12") == [replaced]
    assert repo.list_overrides(month="2026-11") == []

    with pytest.raises(ValidationError):
        repo.put_override(CalendarOverride(day, "DAY_OFF", 480))
    with pytest.raises(ValidationError):
        repo.put_override(CalendarOverride(day, "WORKDAY", 0))
    with pytest.raises(ValidationError):
        repo.put_override(CalendarOverride(day, "WORKDAY", 1441))
    with pytest.raises(ValidationError):
        repo.put_override(CalendarOverride(day, "HOLIDAY", 0))  # type: ignore[arg-type]

    assert repo.delete_override(day) is True
    assert repo.delete_override(day) is False
    assert repo.get_override(day) is None
    repo.close()


def test_day_off_norm_zero_enforced_by_db_check(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        with repo.write_transaction():
            repo._connection.execute(
                "INSERT INTO calendar_overrides (date, kind, norm_minutes, comment) VALUES (?, ?, ?, ?)",
                ("2026-12-12", "DAY_OFF", 60, None),
            )
    repo.close()


def test_atomic_workday_transfer_via_write_transaction(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    source, target = date(2026, 12, 7), date(2026, 12, 12)
    with repo.write_transaction():
        repo.put_override(CalendarOverride(source, "DAY_OFF", 0, "Перенос"))
        repo.put_override(CalendarOverride(target, "WORKDAY", 480, "Перенесённый день"))
    assert repo.get_override(source).kind == "DAY_OFF"  # type: ignore[union-attr]
    assert repo.get_override(target).norm_minutes == 480  # type: ignore[union-attr]
    repo.close()


def test_transfer_rollback_on_failure(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    source, target = date(2026, 12, 7), date(2026, 12, 12)
    with pytest.raises(ValidationError):
        with repo.write_transaction():
            repo.put_override(CalendarOverride(source, "DAY_OFF", 0, "Перенос"))
            repo.put_override(CalendarOverride(target, "WORKDAY", 0))  # невалидно
    assert repo.get_override(source) is None
    assert repo.get_override(target) is None
    repo.close()


# ------------------------------------------------------------ идемпотентность


def test_idempotent_replay_does_not_duplicate(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    calls: list[int] = []

    def operation() -> tuple[int, dict | None]:
        calls.append(1)
        interval = repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
        return 201, {"id": interval.id}

    status, body, replayed = repo.run_idempotent("key-1", "hash-1", operation)
    assert (status, replayed) == (201, False)
    first_id = body["id"]

    status, body, replayed = repo.run_idempotent("key-1", "hash-1", operation)
    assert (status, body, replayed) == (201, {"id": first_id}, True)
    assert len(calls) == 1

    _, total = repo.list_intervals()
    assert total == 1
    repo.close()


def test_idempotent_key_reused_with_other_body(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.run_idempotent("key-1", "hash-1", lambda: (201, {"a": 1}))
    with pytest.raises(ConflictError) as exc:
        repo.run_idempotent("key-1", "hash-2", lambda: (201, {"a": 2}))
    assert exc.value.code == "IDEMPOTENCY_KEY_REUSED"
    repo.close()


def test_idempotent_failure_rolls_back_key(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)

    def operation() -> tuple[int, dict | None]:
        repo.create_interval(moscow(2026, 12, 3, 10, 0, 0), moscow(2026, 12, 3, 13, 0, 0), BASE)
        raise AssertionError("не должна быть достигнута эта строка")

    with pytest.raises(ConflictError):
        repo.run_idempotent("key-fail", "hash", operation)

    # Повтор после отката выполняет операцию заново.
    status, _, replayed = repo.run_idempotent("key-fail", "hash", lambda: (200, None))
    assert (status, replayed) == (200, False)
    repo.close()


# --------------------------------------------------------------- транзакции


def test_nested_write_transaction_commits_once(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with repo.write_transaction():
        with repo.write_transaction():
            repo.put_override(CalendarOverride(date(2026, 12, 7), "DAY_OFF", 0))
    assert repo.get_override(date(2026, 12, 7)) is not None
    repo.close()


def test_outer_transaction_rollback_on_inner_error(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(ValidationError):
        with repo.write_transaction():
            repo.put_override(CalendarOverride(date(2026, 12, 7), "DAY_OFF", 0))
            with repo.write_transaction():
                raise ValidationError("откат всего")
    assert repo.get_override(date(2026, 12, 7)) is None
    repo.close()


def test_pragmas_and_schema(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    conn = repo._connection
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    assert {"work_intervals", "calendar_overrides", "idempotency_keys", "schema_migrations"} <= tables
    indexes = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    }
    assert "uq_one_active_interval" in indexes
    assert [row[0] for row in conn.execute("SELECT version FROM schema_migrations")] == [1, 2, 3, 4, 5]
    repo.close()


def test_db_level_unique_active_index(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.start_interval(moscow(2026, 12, 3, 9, 0, 0), BASE)
    with pytest.raises(sqlite3.IntegrityError):
        with repo.write_transaction():
            repo._connection.execute(
                "INSERT INTO work_intervals (installation_id, start_at, end_at, created_at, updated_at, version, deleted_at) "
                "VALUES (?, ?, NULL, ?, ?, 1, NULL)",
                (
                    repo.current_installation_id(),
                    format_moscow(moscow(2026, 12, 3, 10, 0, 0)), format_moscow(BASE), format_moscow(BASE),
                ),
            )
    repo.close()


# ------------------------------------------------- миграции и предшествующий бэкап


def test_migration_v3_adds_comment_to_existing_intervals(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    clock = MutableClock()
    repo = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo.initialize()
    interval = repo.create_interval(
        moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE
    )
    repo.close()

    # Воспроизводим схему v2: у прежних записей поля comment ещё не было.
    conn = sqlite3.connect(db)
    try:
        conn.execute("ALTER TABLE work_intervals DROP COLUMN comment")
        conn.execute("DELETE FROM schema_migrations WHERE version = 3")
        conn.commit()
    finally:
        conn.close()

    migrated = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    migrated.initialize()
    try:
        restored = migrated.get_interval(interval.id)
        assert restored.comment is None
        columns = {
            row[1] for row in migrated._connection.execute("PRAGMA table_info(work_intervals)")
        }
        assert "comment" in columns
        assert len(list((tmp_path / "backups").glob("*.db"))) == 1
    finally:
        migrated.close()


def test_migration_v4_creates_empty_immutable_audit_for_existing_data(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    clock = MutableClock()
    repo = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo.initialize()
    interval = repo.create_interval(
        moscow(2026, 12, 3, 9, 0, 0),
        moscow(2026, 12, 3, 12, 0, 0),
        BASE,
        comment="Сохранить при миграции",
    )
    repo.close()

    # Возвращаем временную БД в схему v3 с уже существующими записями.
    conn = sqlite3.connect(db)
    try:
        conn.execute("DROP TABLE audit_events")
        conn.execute("DELETE FROM schema_migrations WHERE version = 4")
        conn.commit()
    finally:
        conn.close()

    migrated = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    migrated.initialize()
    try:
        assert migrated.get_interval(interval.id).comment == "Сохранить при миграции"
        assert migrated._connection.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
        triggers = {
            row[0]
            for row in migrated._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'audit_events'"
            )
        }
        assert triggers == {"audit_events_no_update", "audit_events_no_delete"}
        assert len(list((tmp_path / "backups").glob("*.db"))) == 1
    finally:
        migrated.close()


def test_migration_creates_pre_backup(tmp_path, monkeypatch) -> None:
    db = tmp_path / "time-tracker.db"
    clock = MutableClock()
    repo = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo.initialize()
    interval = repo.create_interval(moscow(2026, 12, 3, 9, 0, 0), moscow(2026, 12, 3, 12, 0, 0), BASE)
    repo.close()

    # Возвращаем базу к v1, чтобы миграция 2 снова стала незавершённой.
    conn = sqlite3.connect(db)
    try:
        conn.execute("DELETE FROM schema_migrations WHERE version = 2")
        conn.execute("DROP TABLE app_defaults")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setitem(
        repository_module._MIGRATIONS,
        2,
        ("ALTER TABLE work_intervals ADD COLUMN note TEXT",),
    )
    repo2 = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo2.initialize()
    try:
        versions = [
            row[0]
            for row in repo2._connection.execute("SELECT version FROM schema_migrations").fetchall()
        ]
        assert versions == [1, 2, 3, 4, 5]
        assert repo2.get_interval(interval.id).id == interval.id

        backups = sorted((tmp_path / "backups").glob("*.db"))
        assert len(backups) == 1
        check = sqlite3.connect(backups[0])
        try:
            rows = check.execute("SELECT id FROM work_intervals").fetchall()
        finally:
            check.close()
        assert [(interval.id,)] == rows
    finally:
        repo2.close()
