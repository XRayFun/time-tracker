"""Конфигурация логирования backend: ротация, UTF-8, маскирование секретов."""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler

from time_tracker.paths import ensure_runtime_dirs, data_dir

LOG_FILE_NAME = "backend.log"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 5

# Значения, которые никогда не должны попадать в журнал.
# 1) Значение заголовка/pairs вида key: Bearer <token> / key="Bearer <token>".
_KEY_VALUE_RE = re.compile(
    r"(?i)((?:authorization|api[_-]?key|token|bearer|password|secret)[\"']?\s*[:=]\s*[\"']?)"
    r"(?:bearer\s+)?[^\s\"',&}]+"
)
# 2) Отдельный Bearer-токен в произвольном тексте: "Bearer <token>".
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.~=+/]{6,}")


def redact(value: str) -> str:
    """Удаляет секреты из произвольной строки (параметров, сообщений)."""
    if not value:
        return value
    result = _BEARER_RE.sub(r"\1<redacted>", value)
    result = _KEY_VALUE_RE.sub(r"\1<redacted>", result)
    return result


class RedactingFilter(logging.Filter):
    """Фильтр-редактор: маскирует Authorization/tokens в записи журнала."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            record.msg = redact(str(record.msg))
            if record.args:
                # Подстановка выполняется позже; редактируем безопасно.
                if isinstance(record.args, dict):
                    record.args = {
                        k: redact(str(v)) if isinstance(v, str) else v
                        for k, v in record.args.items()
                    }
                else:
                    record.args = tuple(
                        redact(str(a)) if isinstance(a, str) else a
                        for a in record.args
                    )
        except Exception:  # pragma: no cover - фильтр не должен ломать лог
            pass
        return True


class ExpectedDisconnectFilter(logging.Filter):
    """Подавляет только штатный WinError 10054 при закрытии TCP peer.

    Proactor в Windows пишет это ожидаемое событие через root logger asyncio
    и точный callback. Любые иные ошибки и callback проходят с traceback.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        if sys.platform != "win32":
            return True
        if record.name != "asyncio" or record.funcName != "_call_connection_lost":
            return True
        error = record.exc_info[1] if record.exc_info else None
        return not (
            isinstance(error, ConnectionResetError)
            and getattr(error, "winerror", None) == 10054
        )


def log_file_path() -> "object":
    from pathlib import Path

    return Path(data_dir()) / "logs" / LOG_FILE_NAME


def setup_logging(level: int = logging.INFO) -> logging.Handler:
    """Настраивает корневой логгер backend; возвращает основной handler."""
    ensure_runtime_dirs()
    path = log_file_path()
    handler = RotatingFileHandler(
        str(path), maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler.addFilter(RedactingFilter())
    handler.addFilter(ExpectedDisconnectFilter())

    root = logging.getLogger()
    root.setLevel(level)
    # Заменяем существующие handlers, чтобы конфигурация была единственной.
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)

    # Uvicorn-логгеры тоже проходят через корневой handler с фильтром.
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True

    return handler


__all__ = ["RedactingFilter", "ExpectedDisconnectFilter", "redact", "setup_logging", "LOG_FILE_NAME"]
