"""IntervalService — журнал: создание, чтение, редактирование, удаление, восстановление."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from ..domain.errors import ConflictError, NotFoundError, ValidationError
from ..domain.models import INTERVAL_COMMENT_MAX_LENGTH, WorkInterval
from ..domain.time import require_moscow_datetime
from .tracking import intervals_overlap, list_for_range, require_end_after_start, require_not_future

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
_COMMENT_UNCHANGED = object()


def normalize_interval_comment(comment: str | None) -> str | None:
    """Убирает внешние пробелы; пустой комментарий хранится как NULL."""
    if comment is None:
        return None
    normalized = comment.strip()
    if len(normalized) > INTERVAL_COMMENT_MAX_LENGTH:
        raise ValidationError(
            f"Комментарий не должен превышать {INTERVAL_COMMENT_MAX_LENGTH} символов",
            code="INVALID_INTERVAL_COMMENT",
            details={"max_length": INTERVAL_COMMENT_MAX_LENGTH},
        )
    return normalized or None


def parse_iso_date(value: date | str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Некорректная дата, ожидается YYYY-MM-DD", code="INVALID_DATE") from exc


def parse_month(value: str) -> tuple[date, date]:
    """Возвращает (первый день месяца 00:00, первый день следующего месяца)."""
    if not isinstance(value, str):
        raise ValidationError("Некорректный месяц, ожидается YYYY-MM", code="INVALID_MONTH")
    parts = value.split("-")
    if len(parts) != 2:
        raise ValidationError("Некорректный месяц, ожидается YYYY-MM", code="INVALID_MONTH")
    try:
        year, month = int(parts[0]), int(parts[1])
        first = date(year, month, 1)
    except ValueError as exc:
        raise ValidationError("Некорректный месяц, ожидается YYYY-MM", code="INVALID_MONTH") from exc
    if month == 12:
        next_first = date(year + 1, 1, 1)
    else:
        next_first = date(year, month + 1, 1)
    return first, next_first


class IntervalService:
    """Сценарии над журналом интервалов. Низкоуровневые инварианты остаются в репозитории.

    Редактирование активной записи: update(id, start_at=...) с end_at=None
    сохраняет активное состояние (None означает «поле не передано», а не очистку).
    """

    def __init__(self, repo: Any, clock: Any) -> None:
        self._repo = repo
        self._clock = clock

    # --- чтение -----------------------------------------------------------

    def list(
        self,
        *,
        month: str | None = None,
        from_date: date | str | None = None,
        to_date: date | str | None = None,
        active: bool | None = None,
        include_deleted: bool = False,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = int(limit)
        offset = int(offset)
        if limit < 1 or limit > MAX_LIMIT:
            raise ValidationError(
                f"limit должен быть в диапазоне 1..{MAX_LIMIT}",
                code="INVALID_LIMIT",
            )
        if offset < 0:
            raise ValidationError("offset не может быть отрицательным", code="INVALID_OFFSET")
        if (from_date is None) != (to_date is None):
            raise ValidationError("from и to передаются вместе", code="INVALID_RANGE")
        if month is not None and from_date is not None:
            raise ValidationError("month и from/to взаимоисключающие", code="INVALID_RANGE")

        if month is not None:
            first, next_first = parse_month(month)
            items = list_for_range(
                self._repo,
                first,
                next_first - timedelta(days=1),
                include_deleted=include_deleted,
            )
            total = len(items)
        elif from_date is not None:
            start_day = parse_iso_date(from_date)
            end_day = parse_iso_date(to_date)
            if end_day < start_day:
                raise ValidationError("to не может быть раньше from", code="INVALID_RANGE")
            items = list_for_range(
                self._repo,
                start_day,
                end_day,
                include_deleted=include_deleted,
            )
            total = len(items)
        else:
            items, total = self._repo.list_intervals(
                active=active,
                include_deleted=include_deleted,
                limit=limit,
                offset=offset,
            )
            return {"items": list(items), "total": total, "limit": limit, "offset": offset}

        if active is not None:
            items = [i for i in items if i.active == active]
        total = len(items)
        page = list(items)[offset : offset + limit]
        return {"items": page, "total": total, "limit": limit, "offset": offset}

    def get(self, interval_id: int) -> WorkInterval:
        interval = self._repo.get_interval(interval_id)
        if interval is None:
            raise NotFoundError(f"Интервал {interval_id} не найден", code="INTERVAL_NOT_FOUND")
        return interval    # --- мутации -----------------------------------------------------------

    def create(
        self, start_at: datetime, end_at: datetime, *, comment: str | None = None
    ) -> WorkInterval:
        now = require_moscow_datetime(self._clock.now())
        start = require_not_future(start_at, now, field_name="start_at")
        end = require_not_future(end_at, now, field_name="end_at")
        require_end_after_start(start, end)
        normalized_comment = normalize_interval_comment(comment)
        with self._repo.write_transaction():
            self._check_overlap(start, end, exclude_id=None)
            return self._repo.create_interval(start, end, now, comment=normalized_comment)

    def update(
        self,
        interval_id: int,
        *,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        version: int,
        comment: str | None | object = _COMMENT_UNCHANGED,
    ) -> WorkInterval:
        """None для start_at/end_at означает «поле не меняется».

        Так редактируется и активная запись: передача только start_at сохраняет
        end_at=None и не закрывает интервал. Для comment используется sentinel:
        не передано — сохранить, явный None/пустая строка — очистить.
        """
        now = require_moscow_datetime(self._clock.now())
        with self._repo.write_transaction():
            existing = self.get(interval_id)
            if existing.version != version:
                raise ConflictError(
                    "Конфликт версии записи",
                    code="VERSION_CONFLICT",
                    details={"expected_version": version, "actual_version": existing.version},
                )
            new_start = existing.start_at if start_at is None else require_moscow_datetime(start_at)
            new_end = existing.end_at if end_at is None else require_moscow_datetime(end_at)
            new_comment = (
                existing.comment
                if comment is _COMMENT_UNCHANGED
                else normalize_interval_comment(comment)  # type: ignore[arg-type]
            )
            if start_at is not None:
                new_start = require_not_future(new_start, now, field_name="start_at")
            if end_at is not None:
                new_end = require_not_future(new_end, now, field_name="end_at")
            if new_end is not None:
                require_end_after_start(new_start, new_end)
            self._check_overlap(new_start, new_end, exclude_id=interval_id)
            return self._repo.update_interval(
                interval_id,
                start_at=new_start,
                end_at=new_end,
                expected_version=version,
                updated_at=now,
                comment=new_comment,
            )

    def delete(self, interval_id: int) -> WorkInterval:
        now = require_moscow_datetime(self._clock.now())
        with self._repo.write_transaction():
            self.get(interval_id)
            return self._repo.delete_interval(interval_id, now)

    def restore(self, interval_id: int) -> WorkInterval:
        now = require_moscow_datetime(self._clock.now())
        with self._repo.write_transaction():
            self.get(interval_id)
            return self._repo.restore_interval(interval_id, now)

    # --- внутреннее ---------------------------------------------------------

    def _check_overlap(
        self,
        start_at: datetime,
        end_at: datetime | None,
        *,
        exclude_id: int | None,
    ) -> None:
        start_day: date = start_at.date()
        end_day = (end_at or start_at).date()
        items = list_for_range(
            self._repo,
            start_day,
            end_day,
            include_deleted=False,
            installation_scoped=True,
        )
        conflicts = [
            item.id
            for item in items
            if item.id != exclude_id and intervals_overlap(item, start_at, end_at)
        ]
        if conflicts:
            raise ConflictError(
                "Интервал пересекается с существующей записью",
                code="INTERVAL_OVERLAP",
                details={"conflicting_interval_ids": sorted(conflicts)},
            )
