"""Стабильный UUID установки и контекст источника для центрального backend."""

from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

INSTALLATION_HEADER = "X-TimeTracker-Installation"
_request_installation: ContextVar[str | None] = ContextVar(
    "time_tracker_installation",
    default=None,
)


def validate_installation_id(value: str) -> str:
    """Проверить только формат/namespace, а не владельца или авторизацию.

    Bearer-токен — единый знак доверия владельца и всех его установок.
    UUID не является вторым credential и не образует tenant boundary.
    """
    code = str(uuid.UUID(str(value).strip())).lower()
    if len(code) != 36:
        raise ValueError("Invalid installation identifier")
    return code


def read_installation_id(path: Path | str) -> str | None:
    file_path = Path(path)
    try:
        value = file_path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    try:
        return validate_installation_id(value)
    except ValueError as exc:
        raise ValueError(f"Файл идентификатора установки повреждён: {file_path}") from exc


def resolve_installation_id(path: Path | str) -> str:
    """Прочитать или атомарно создать UUID конкретной установки."""
    file_path = Path(path)
    existing = read_installation_id(file_path)
    if existing is not None:
        return existing
    created = str(uuid.uuid4())
    file_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = file_path.with_suffix(".tmp")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        descriptor = os.open(temporary, flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii", newline="\n") as handle:
            handle.write(created + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, file_path)
    finally:
        temporary.unlink(missing_ok=True)
    return created


@contextmanager
def installation_context(code: str | None) -> Iterator[None]:
    code = validate_installation_id(code) if code is not None else None
    token = _request_installation.set(code)
    try:
        yield
    finally:
        _request_installation.reset(token)


def request_installation_id() -> str | None:
    return _request_installation.get()
