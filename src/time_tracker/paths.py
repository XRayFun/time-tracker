"""Runtime root: Documents для новой установки, прежний каталог — при наличии данных."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Публичные aliases os/sys сохраняются для совместимости с существующими
# тестами и внешними точками настройки frozen-режима.


def project_root() -> Path:
    # Имя оставлено для совместимости; возвращает выбранный runtime root.
    from .storage.config import runtime_directory

    return runtime_directory()


def data_dir() -> Path:
    return project_root() / "data"


def reports_dir() -> Path:
    return project_root() / "reports"


def ensure_runtime_dirs() -> None:
    for path in (data_dir(), data_dir() / "backups", data_dir() / "logs", reports_dir()):
        path.mkdir(parents=True, exist_ok=True)
