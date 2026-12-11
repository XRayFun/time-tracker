"""Токен локального API: окружение приоритетнее файла проекта.

Токен никогда не логируется и не выводится в чат.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
from pathlib import Path

from .errors import ApiError

TOKEN_ENV_VAR = "TIME_TRACKER_API_TOKEN"
TOKEN_FILE_RELATIVE = ("data", "api-token")
AUDIT_KEY_ENV_VAR = "TIME_TRACKER_AUDIT_KEY"
AUDIT_KEY_FILE_RELATIVE = ("data", "audit-key")

logger = logging.getLogger("time_tracker.api")


def token_file_path(project_dir: Path) -> Path:
    return project_dir.joinpath(*TOKEN_FILE_RELATIVE)


def resolve_token(token: str | None, project_dir: Path) -> str:
    """Явный токен > переменная окружения > файл data/api-token (atomic create)."""
    if token:
        return token
    env_value = os.environ.get(TOKEN_ENV_VAR, "").strip()
    if env_value:
        return env_value
    path = token_file_path(project_dir)
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    new_token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(new_token)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    logger.info("Создан файл токена API: %s", path)
    return new_token


def resolve_audit_key(explicit: bytes | None, project_dir: Path) -> bytes:
    """Независимый HMAC-ключ аудита: аргумент > env > файл data/audit-key."""
    if explicit is not None:
        if len(explicit) < 32:
            raise ValueError("Ключ аудита должен содержать не менее 32 байт")
        return explicit
    env_value = os.environ.get(AUDIT_KEY_ENV_VAR, "").strip()
    path = project_dir.joinpath(*AUDIT_KEY_FILE_RELATIVE)
    encoded = env_value
    if not encoded and path.is_file():
        encoded = path.read_text(encoding="utf-8").strip()
    if encoded:
        try:
            key = bytes.fromhex(encoded)
        except ValueError as exc:
            raise ValueError("Ключ аудита должен быть hex-строкой") from exc
        if len(key) < 32:
            raise ValueError("Ключ аудита должен содержать не менее 32 байт")
        return key

    key = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(key.hex())
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    logger.info("Создан отдельный ключ целостности аудита: %s", path)
    return key


def verify_bearer(authorization: str | None, expected_token: str) -> None:
    """Проверка заголовка Authorization: Bearer <token>."""
    if not authorization:
        raise ApiError(401, "UNAUTHORIZED", "Отсутствует токен доступа")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise ApiError(401, "UNAUTHORIZED", "Отсутствует токен доступа")
    if not hmac.compare_digest(value.strip(), expected_token):
        raise ApiError(401, "INVALID_TOKEN", "Неверный токен доступа")
