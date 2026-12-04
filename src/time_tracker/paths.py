"""Расположение файлов проекта; runtime-данные не покидают каталог проекта."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def project_root() -> Path:
    configured = os.environ.get("TIME_TRACKER_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    if getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        # Штатная сборка содержит dist/backend/backend.exe и dist/ui/ui.exe.
        # Оба процесса должны использовать одну БД и один API-токен в dist/.
        if executable_dir.name in {"backend", "ui"} and executable_dir.parent.name == "dist":
            return executable_dir.parent
        return executable_dir
    return Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    return project_root() / "data"


def reports_dir() -> Path:
    return project_root() / "reports"


def ensure_runtime_dirs() -> None:
    for path in (data_dir(), data_dir() / "backups", data_dir() / "logs", reports_dir()):
        path.mkdir(parents=True, exist_ok=True)
