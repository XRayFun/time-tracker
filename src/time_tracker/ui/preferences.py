"""Локальные настройки desktop GUI; не входят в серверный рабочий профиль."""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..paths import data_dir

PREFERENCES_VERSION = 1


class UiPreferences:
    """Маленький атомарный JSON только с клиентскими предпочтениями."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else data_dir() / "ui-preferences.json"

    def read(self) -> dict:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, UnicodeError, ValueError):
            return {}

    def write(self, values: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        content = dict(values)
        content["version"] = PREFERENCES_VERSION
        temporary = self.path.with_suffix(".json.tmp")
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(content, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
