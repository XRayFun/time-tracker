"""Тесты хранения профиля настроек: defaults, custom, версии, миграция v2, откат."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from time_tracker.domain.errors import ConflictError, ValidationError
from time_tracker.domain.schedule import WEEKLY_NORM_MINUTES
from time_tracker.domain.settings import DefaultSchedule, WeekdayDefault
from time_tracker.storage import settings as settings_storage
from time_tracker.storage.repository import SQLiteRepository

MOSCOW = ZoneInfo("Europe/Moscow")


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def make_repo(tmp_path, *, name: str = "time-tracker.db") -> tuple[SQLiteRepository, MutableClock]:
    clock = MutableClock(datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW))
    repo = SQLiteRepository(tmp_path / name, now=clock)
    repo.initialize()
    return repo, clock


# ------------------------------------------------------------------ defaults


def test_defaults_when_no_profile(tmp_path) -> None:
    repo, clock = make_repo(tmp_path)
    envelope = repo.get_default_settings()
    assert envelope.version == 1
    assert envelope.updated_at == clock.value
    norms = tuple(day.norm_minutes for day in envelope.schedule.days)
    assert norms == WEEKLY_NORM_MINUTES == (480, 480, 480, 480, 405, 0, 0)
    assert envelope.schedule == DefaultSchedule.default()
    repo.close()


def test_get_default_schedule_provider(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    schedule = repo.get_default_schedule()
    assert schedule == DefaultSchedule.default()
    # Работает как provider для WorkSchedule: день недели -> норма.
    assert schedule.days[4].norm_minutes == 405
    repo.close()


# -------------------------------------------------------------- custom save


def test_save_custom_profile_and_reopen(tmp_path) -> None:
    repo, clock = make_repo(tmp_path)
    custom = DefaultSchedule(
        work_start="10:00",
        work_end="19:00",
        lunch_start="14:00",
        lunch_end="15:00",
        days=tuple(
            WeekdayDefault(
                weekday=i,
                kind="WORKDAY" if i < 5 else "DAY_OFF",
                norm_minutes=360 if i < 5 else 0,
            )
            for i in range(7)
        ),
    )
    envelope = repo.update_default_settings(custom, expected_version=1)
    assert envelope.version == 2
    assert envelope.schedule == custom
    assert envelope.updated_at == clock.value

    repo.close()
    repo2, _ = make_repo(tmp_path)
    reopened = repo2.get_default_settings()
    assert reopened.version == 2
    assert reopened.schedule == custom
    repo2.close()


def test_explicit_updated_at_is_used(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    stamp = datetime(2026, 12, 1, 9, 30, 0, tzinfo=MOSCOW)
    envelope = repo.update_default_settings(DefaultSchedule.default(), 1, updated_at=stamp)
    assert envelope.updated_at == stamp
    repo.close()


def test_explicit_updated_at_naive_rejected(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(ValidationError):
        repo.update_default_settings(
            DefaultSchedule.default(), 1, updated_at=datetime(2026, 12, 1, 9, 30, 0)
        )
    repo.close()


# ------------------------------------------------------- optimistic locking


def test_wrong_version_conflict(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(ConflictError) as exc_info:
        repo.update_default_settings(DefaultSchedule.default(), expected_version=5)
    assert exc_info.value.code == "SETTINGS_VERSION_CONFLICT"
    repo.close()


def test_wrong_version_conflict_after_update(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.update_default_settings(DefaultSchedule.default(), 1)
    with pytest.raises(ConflictError) as exc_info:
        repo.update_default_settings(DefaultSchedule.default(), expected_version=1)
    assert exc_info.value.code == "SETTINGS_VERSION_CONFLICT"
    assert exc_info.value.details["actual_version"] == 2
    assert repo.get_default_settings().version == 2
    repo.close()


@pytest.mark.parametrize("bad", ["1", 1.5, True, None])
def test_non_integer_version_rejected(tmp_path, bad) -> None:
    repo, _ = make_repo(tmp_path)
    with pytest.raises(ValidationError) as exc_info:
        repo.update_default_settings(DefaultSchedule.default(), expected_version=bad)
    assert exc_info.value.code == "INVALID_SETTINGS_VERSION"
    assert repo.get_default_settings().version == 1
    repo.close()


def test_concurrent_updates_single_winner(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    clock = MutableClock(datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW))
    repo_a = SQLiteRepository(db, now=clock)
    repo_a.initialize()
    repo_b = SQLiteRepository(db, now=clock)
    repo_b.initialize()

    results: dict[str, str] = {}
    barrier = threading.Barrier(2)

    def run(repo: SQLiteRepository, tag: str) -> None:
        barrier.wait()
        try:
            repo.update_default_settings(DefaultSchedule.default(), expected_version=1)
            results[tag] = "OK"
        except ConflictError as exc:
            assert exc.code == "SETTINGS_VERSION_CONFLICT"
            results[tag] = "CONFLICT"

    threads = [
        threading.Thread(target=run, args=(repo_a, "a")),
        threading.Thread(target=run, args=(repo_b, "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Ровно один победитель, другой получил SETTINGS_VERSION_CONFLICT.
    assert sorted(results.values()) == ["CONFLICT", "OK"]
    assert repo_a.get_default_settings().version == 2
    repo_a.close()
    repo_b.close()


# --------------------------------------------------------- damaged profile


def test_damaged_json_raises_domain_error(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.update_default_settings(DefaultSchedule.default(), 1)
    repo._connection.execute(
        "UPDATE app_defaults SET schedule_json = '{broken json' WHERE id = 1"
    )
    with pytest.raises(ValidationError) as exc_info:
        repo.get_default_settings()
    assert exc_info.value.code == "INVALID_PROFILE"
    repo.close()


def test_wrong_json_shape_raises_domain_error(tmp_path) -> None:
    repo, _ = make_repo(tmp_path)
    repo.update_default_settings(DefaultSchedule.default(), 1)
    repo._connection.execute(
        "UPDATE app_defaults SET schedule_json = ? WHERE id = 1",
        (json.dumps(["not", "an", "object"]),),
    )
    with pytest.raises(ValidationError) as exc_info:
        repo.get_default_settings()
    assert exc_info.value.code == "INVALID_PROFILE"
    repo.close()


# ------------------------------------------------- migration v2 and rollback


def test_migration_v2_creates_app_defaults_v1_kept(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    clock = MutableClock(datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW))
    repo = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo.initialize()
    start = datetime(2026, 12, 3, 9, 0, 0, tzinfo=MOSCOW)
    interval = repo.create_interval(start, datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW), start)
    repo.close()

    repo2 = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo2.initialize()
    applied = {row[0] for row in repo2._connection.execute(
        "SELECT version FROM schema_migrations").fetchall()}
    assert applied == {1, 2, 3, 4, 5}
    # v1 данные не тронуты.
    assert repo2.get_interval(interval.id).id == interval.id
    # Профиль по умолчанию доступен.
    assert repo2.get_default_settings().version == 1
    repo2.close()


def test_failed_migration_v2_leaves_v1_intact(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    clock = MutableClock(datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW))
    repo = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo.initialize()
    start = datetime(2026, 12, 3, 9, 0, 0, tzinfo=MOSCOW)
    interval_id = repo.create_interval(
        start, datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW), start
    ).id
    repo.close()

    # Возвращаем базу к состоянию "только v1": убираем объекты и записи v2/v3/v4.
    conn = sqlite3.connect(db)
    try:
        conn.execute("DELETE FROM schema_migrations WHERE version > 1")
        conn.execute("DROP TABLE app_defaults")
        conn.execute("DROP INDEX IF EXISTS uq_one_active_interval")
        conn.execute("DROP INDEX IF EXISTS ix_intervals_installation")
        conn.execute("ALTER TABLE work_intervals DROP COLUMN comment")
        conn.execute("ALTER TABLE work_intervals DROP COLUMN installation_id")
        conn.execute("ALTER TABLE idempotency_keys DROP COLUMN installation_id")
        conn.execute("DROP TABLE audit_events")
        conn.commit()
    finally:
        conn.close()

    originals = settings_storage._MIGRATION_2_STATEMENTS
    broken = originals[:1] + ("CREATE TABLE broken_v2 (",) + originals[1:]
    settings_storage._MIGRATION_2_STATEMENTS = broken
    try:
        repo2 = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
        with pytest.raises(sqlite3.OperationalError):
            repo2.initialize()
        repo2.close()
    finally:
        settings_storage._MIGRATION_2_STATEMENTS = originals

    # Откат: частичная миграция не записана — база всё ещё на v1.
    check = sqlite3.connect(db)
    try:
        applied = {row[0] for row in check.execute(
            "SELECT version FROM schema_migrations").fetchall()}
        tables = {
            row[0] for row in check.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        check.close()
    assert applied == {1}
    assert "app_defaults" not in tables and "broken_v2" not in tables

    # Повторный запуск после исправления: миграция v2 проходит начисто, v1 данные целы.
    repo3 = SQLiteRepository(db, now=clock, backup_dir=tmp_path / "backups")
    repo3.initialize()
    applied = {row[0] for row in repo3._connection.execute(
        "SELECT version FROM schema_migrations").fetchall()}
    assert applied == {1, 2, 3, 4, 5}
    assert repo3.get_interval(interval_id).id == interval_id
    assert repo3.get_default_settings().version == 1
    repo3.close()
