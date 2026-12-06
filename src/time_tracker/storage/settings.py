"""Хранение профиля настроек по умолчанию (таблица app_defaults, schema v2).

Чтение всегда проходит через ``DefaultSchedule.from_dict`` (domain): повреждённый
JSON или некорректная форма профиля поднимают доменную ``ValidationError``.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..domain.errors import ValidationError
from ..domain.settings import DefaultSchedule, DefaultSettingsEnvelope
from ..domain.time import parse_moscow_datetime

_APP_DEFAULTS_TABLE = """
CREATE TABLE IF NOT EXISTS app_defaults (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    schedule_json TEXT NOT NULL,
    version       INTEGER NOT NULL CHECK (version >= 1),
    updated_at    TEXT NOT NULL
)
"""

# Вызывается в момент миграции (не на импорте), чтобы тесты могли подменить
# набор операторов и проверить откат частично начавшейся миграции v2.
_MIGRATION_2_STATEMENTS: tuple[str, ...] = (_APP_DEFAULTS_TABLE,)


def migration_2_statements() -> tuple[str, ...]:
    return _MIGRATION_2_STATEMENTS


def parse_schedule_payload(payload: Any) -> DefaultSchedule:
    """JSON-данные -> DefaultSchedule с доменной валидацией."""
    return DefaultSchedule.from_dict(payload)


def envelope_from_row(row: sqlite3.Row) -> DefaultSettingsEnvelope:
    """Строка app_defaults -> DefaultSettingsEnvelope (JSON парсится каждый раз)."""
    try:
        payload = json.loads(row["schedule_json"])
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "Профиль настроек по умолчанию повреждён", code="INVALID_PROFILE"
        ) from exc
    schedule = parse_schedule_payload(payload)
    return DefaultSettingsEnvelope(
        schedule=schedule,
        version=int(row["version"]),
        updated_at=parse_moscow_datetime(row["updated_at"]),
    )
