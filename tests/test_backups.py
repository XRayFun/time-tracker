"""Тесты BackupManager: согласованные копии, сутки, ротация, без перезаписи."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from time_tracker.storage.backups import BackupManager
from time_tracker.storage.repository import SQLiteRepository

MOSCOW = ZoneInfo("Europe/Moscow")


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def make_db(tmp_path, when: datetime) -> tuple[SQLiteRepository, int]:
    clock = MutableClock(when)
    repo = SQLiteRepository(tmp_path / "time-tracker.db", now=clock)
    repo.initialize()
    start = datetime(2026, 12, 3, 9, 0, 0, tzinfo=MOSCOW)
    interval = repo.create_interval(start, datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW), start)
    return repo, interval.id


def test_backup_contains_consistent_snapshot(tmp_path) -> None:
    repo, interval_id = make_db(tmp_path, datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW))
    manager = BackupManager(repo._db_path, tmp_path / "backups")
    backup = manager.create_backup()
    assert backup.parent == tmp_path / "backups"
    assert backup.exists()

    check = sqlite3.connect(backup)
    try:
        rows = check.execute("SELECT id FROM work_intervals").fetchall()
    finally:
        check.close()
    assert rows == [(interval_id,)]
    repo.close()


def test_daily_backup_once_per_moscow_day(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 12, 3, 10, 0, 0, tzinfo=MOSCOW))
    db = tmp_path / "time-tracker.db"
    db.touch()
    manager = BackupManager(db, tmp_path / "backups", now=clock)

    first = manager.daily_backup()
    assert first is not None
    # В тот же день повторных копий нет.
    clock.value = datetime(2026, 12, 3, 18, 0, 0, tzinfo=MOSCOW)
    assert manager.daily_backup() is None
    # Новый московский день — новая копия.
    clock.value = datetime(2026, 12, 4, 8, 0, 0, tzinfo=MOSCOW)
    second = manager.daily_backup()
    assert second is not None and second != first
    assert len(manager.list_backups()) == 2


def test_never_overwrites_existing_file(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 12, 3, 12, 0, 0, tzinfo=MOSCOW))
    db = tmp_path / "time-tracker.db"
    db.touch()
    manager = BackupManager(db, tmp_path / "backups", now=clock)
    first = manager.create_backup()
    first.write_bytes(b"original-marker")
    second = manager.create_backup()
    assert second != first
    assert first.read_bytes() == b"original-marker"


def test_backup_of_missing_db_creates_empty_source(tmp_path) -> None:
    manager = BackupManager(tmp_path / "missing.db", tmp_path / "backups")
    backup = manager.create_backup()
    check = sqlite3.connect(backup)
    try:
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        check.close()


def test_rotation_keeps_last_seven(tmp_path) -> None:
    clock = MutableClock(datetime(2026, 12, 20, 12, 0, 0, tzinfo=MOSCOW))
    db = tmp_path / "time-tracker.db"
    db.touch()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    # Девять «старых» суточных копий с валидными именами.
    for day in range(1, 10):
        (backup_dir / f"time-tracker-202612{day:02d}-120000.db").write_bytes(b"")
    manager = BackupManager(db, backup_dir, now=clock)
    manager.daily_backup()
    names = sorted(path.name for path in manager.list_backups())
    assert len(names) == 7
    assert names[0] == "time-tracker-20261204-120000.db"
    assert names[-1] == "time-tracker-20261220-120000.db"


def test_backup_names_are_safe(tmp_path) -> None:
    db = tmp_path / "time-tracker.db"
    db.touch()
    manager = BackupManager(db, tmp_path / "backups")
    backup = manager.create_backup()
    assert backup.name.startswith("time-tracker-")
    assert all(ch.isalnum() or ch in "-_." for ch in backup.name)
    assert backup.suffix == ".db"


def test_corrupt_target_fails_cleanly(tmp_path, monkeypatch) -> None:
    db = tmp_path / "time-tracker.db"
    db.touch()
    manager = BackupManager(db, tmp_path / "backups")

    def broken_copy(target) -> None:
        target.write_bytes(b"not a database")

    monkeypatch.setattr(manager, "_copy_to", broken_copy)
    with pytest.raises(RuntimeError):
        manager.create_backup()
    assert not (tmp_path / "backups").exists() or not list((tmp_path / "backups").glob("*.db"))
