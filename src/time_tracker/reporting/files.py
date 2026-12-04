"""Запись отчётов в файлы без перезаписи существующих (TZ.md §14.3).

Имена: ``work-time-YYYY-MM.md``; при занятом имени — суффикс московского
времени ``_HHMMSS``, при повторном конфликте — порядковые ``_01``, ``_02``…
Создание файла всегда эксклюзивное (``O_CREAT | O_EXCL``), поэтому
параллельные потоки не перезаписывают и не портят файлы друг друга.
"""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime
from pathlib import Path

from ..domain.errors import ConflictError, ValidationError
from ..domain.time import moscow_now, require_moscow_datetime

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_MAX_ORDINAL = 999


class FileReportWriter:
    """Пишет Markdown-отчёт месяца в каталог отчётов, никогда не перезаписывая."""

    def __init__(self, reports_path: Path | str) -> None:
        self._reports_path = Path(reports_path)
        self._lock = threading.Lock()

    @property
    def reports_path(self) -> Path:
        return self._reports_path

    def write(self, month: str, content: str, *, now: datetime | None = None) -> Path:
        """Создать файл отчёта и вернуть его путь.

        ``now`` — момент формирования (московское время); из него берётся
        суффикс ``HHMMSS`` при конфликте имён. Существующие файлы не
        перезаписываются: занятое имя пропускается, берётся следующий
        кандидат.
        """
        if not _MONTH_RE.match(month or ""):
            raise ValidationError(
                "Месяц должен быть в формате YYYY-MM",
                code="INVALID_MONTH",
            )
        moment = require_moscow_datetime(now) if now is not None else moscow_now()
        data = content.encode("utf-8")
        with self._lock:
            self._reports_path.mkdir(parents=True, exist_ok=True)
            for name in self._candidate_names(month, moment):
                candidate = self._reports_path / name
                try:
                    self._exclusive_write(candidate, data)
                except FileExistsError:
                    continue
                return candidate
        raise ConflictError(
            "Не удалось подобрать имя файла отчёта без перезаписи",
            code="REPORT_FILE_COLLISION",
        )

    @staticmethod
    def _candidate_names(month: str, moment: datetime):
        yield f"work-time-{month}.md"
        stem = f"work-time-{month}_{moment.strftime('%H%M%S')}"
        yield f"{stem}.md"
        for ordinal in range(1, _MAX_ORDINAL + 1):
            yield f"{stem}_{ordinal:02d}.md"

    @staticmethod
    def _exclusive_write(path: Path, data: bytes) -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if os.name == "nt":
            flags |= os.O_BINARY
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb", closefd=False) as handle:
                handle.write(data)
                handle.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
