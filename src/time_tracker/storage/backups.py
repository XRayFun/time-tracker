"""Согласованные резервные копии SQLite-хранилища (TZ.md §15.2)."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ..domain.time import moscow_now

_BACKUP_NAME_RE = re.compile(r"^time-tracker-(\d{8})-(\d{6})(?:_(\d{2}))?\.db$")


class BackupManager:
    """Ежедневные копии БД и копии перед миграцией.

    Копия создаётся через sqlite backup API — согласованный снимок,
    безопасный при активных писателях в WAL. Существующие файлы никогда
    не перезаписываются.
    """

    def __init__(
        self,
        db_path: Path | str,
        backup_dir: Path | str | None = None,
        *,
        now: Callable[[], datetime] = moscow_now,
        keep_daily: int = 7,
    ) -> None:
        self._db_path = Path(db_path)
        self._backup_dir = Path(backup_dir) if backup_dir is not None else self._db_path.parent / "backups"
        self._now = now
        self._keep_daily = keep_daily
        self._lock = threading.Lock()

    @property
    def backup_dir(self) -> Path:
        return self._backup_dir

    def create_backup(self, *, reason: str = "manual") -> Path:
        """Создать копию; существующие файлы не перезаписываются."""
        with self._lock:
            self._backup_dir.mkdir(parents=True, exist_ok=True)
            target = self._unique_target()
            self._copy_to(target)
            self._verify(target)
            del reason
            return target

    def daily_backup(self) -> Path | None:
        """Копия один раз в московские календарные сутки."""
        today = self._now().date().strftime("%Y%m%d")
        with self._lock:
            for name in self._list_backup_names():
                if _BACKUP_NAME_RE.match(name) and name.startswith(f"time-tracker-{today}-"):
                    return None
            self._backup_dir.mkdir(parents=True, exist_ok=True)
            target = self._unique_target()
            self._copy_to(target)
            self._verify(target)
            self._cleanup()
            return target

    def _unique_target(self) -> Path:
        stamp = self._now().strftime("%Y%m%d-%H%M%S")
        candidate = self._backup_dir / f"time-tracker-{stamp}.db"
        counter = 1
        while candidate.exists():
            candidate = self._backup_dir / f"time-tracker-{stamp}_{counter:02d}.db"
            counter += 1
        return candidate

    def _copy_to(self, target: Path) -> None:
        if not self._db_path.exists():
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            self._db_path.touch()
        src = sqlite3.connect(self._db_path)
        try:
            dst = sqlite3.connect(target)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()

    def _verify(self, target: Path) -> None:
        try:
            conn = sqlite3.connect(target)
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            target.unlink(missing_ok=True)
            raise RuntimeError(f"Резервная копия {target.name} повреждена: {exc}") from exc
        if row is None or row[0] != "ok":
            target.unlink(missing_ok=True)
            raise RuntimeError(f"Резервная копия {target.name} не прошла integrity_check")

    def _list_backup_names(self) -> list[str]:
        if not self._backup_dir.exists():
            return []
        names = []
        for entry in self._backup_dir.iterdir():
            if entry.is_file() and _BACKUP_NAME_RE.match(entry.name):
                names.append(entry.name)
        return sorted(names)

    def _cleanup(self) -> None:
        names = self._list_backup_names()
        excess = names[:-self._keep_daily] if self._keep_daily > 0 else names
        for name in excess:
            (self._backup_dir / name).unlink(missing_ok=True)

    def list_backups(self) -> list[Path]:
        return [self._backup_dir / name for name in self._list_backup_names()]
