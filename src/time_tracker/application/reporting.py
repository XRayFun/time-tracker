"""Единый генератор отчётов для GUI и API (TZ.md §14).

Один расчётный путь (TimeCalculator) и один Markdown-рендер; активный
интервал учитывается до момента отсечения часов, но его ``end_at`` в БД
не изменяется.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Protocol

from ..domain.calculator import TimeCalculator
from ..domain.errors import ValidationError
from ..domain.models import CalendarOverride, MonthCalculation, WorkInterval
from ..domain.schedule import WorkSchedule
from ..domain.time import MOSCOW_TZ, Clock, require_moscow_datetime
from ..reporting.files import FileReportWriter
from ..reporting.markdown import render_month_report


@dataclass(frozen=True, slots=True)
class ReportResult:
    """Результат генерации отчёта: расчётная модель, Markdown и файл."""

    month: str
    generated_at: datetime
    markdown: str
    file_path: Path | None
    interim: bool
    calculation: MonthCalculation


class ReportRepository(Protocol):
    """Минимальный интерфейс хранилища, необходимый для отчёта."""

    def list_for_range(
        self,
        *,
        month: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[WorkInterval]: ...


class ReportService:
    """Формирует отчёт месяца: расчёт, Markdown и опционально файл."""

    def __init__(
        self,
        repo: ReportRepository,
        clock: Clock,
        calculator: TimeCalculator | None = None,
        schedule: WorkSchedule | None = None,
        reports_path: Path | str | None = None,
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._calculator = calculator if calculator is not None else TimeCalculator()
        self._schedule = schedule if schedule is not None else WorkSchedule()
        self._writer = (
            FileReportWriter(reports_path) if reports_path is not None else None
        )

    def generate(
        self,
        month: str,
        *,
        include_active: bool = True,
        save_to_file: bool = False,
    ) -> ReportResult:
        """Рассчитать месяц, отрендерить Markdown и при необходимости сохранить файл."""
        now = require_moscow_datetime(self._clock.now())
        _ensure_not_future(month, now)

        intervals = self._list_intervals(month)
        rules = self._schedule.rules_for_month(month, self._list_overrides(month))
        calculation = self._calculator.calculate_month(
            month,
            intervals,
            rules,
            now,
            include_active,
        )
        markdown = render_month_report(calculation)

        file_path: Path | None = None
        if save_to_file:
            if self._writer is None:
                raise ValidationError(
                    "Каталог отчётов не задан",
                    code="REPORTS_PATH_REQUIRED",
                )
            file_path = self._writer.write(month, markdown, now=calculation.generated_at)
        return ReportResult(
            month=month,
            generated_at=calculation.generated_at,
            markdown=markdown,
            file_path=file_path,
            interim=calculation.interim,
            calculation=calculation,
        )

    def _list_intervals(self, month: str) -> list[WorkInterval]:
        """Выборка интервалов с пересечением месяца; адаптация к варианту репозитория."""
        month_start, month_end = _month_bounds(month)
        method = getattr(self._repo, "list_for_range", None)
        if method is not None:
            try:
                return list(method(month=month))
            except TypeError:
                return list(
                    method(date_from=month_start, date_to=month_end)
                )
        fallback = getattr(self._repo, "list_intervals", None)
        if fallback is not None:
            return list(
                fallback(month=month, include_deleted=False, limit=10**9)
            )
        raise ValidationError(
            "Хранилище не поддерживает выборку интервалов за месяц",
            code="REPOSITORY_UNSUPPORTED",
        )

    def _list_overrides(self, month: str) -> Iterable[CalendarOverride]:
        for name in (
            "list_overrides",
            "list_calendar_overrides",
            "overrides_for_month",
            "list_overrides_for_month",
        ):
            method = getattr(self._repo, name, None)
            if method is None:
                continue
            try:
                return list(method(month=month))
            except TypeError:
                return list(method())
        return ()


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    try:
        year_text, month_text = month.split("-")
        year = int(year_text)
        month_number = int(month_text)
    except (AttributeError, ValueError) as exc:
        raise ValidationError(
            "Месяц должен быть в формате YYYY-MM",
            code="INVALID_MONTH",
        ) from exc
    if not 1 <= month_number <= 12:
        raise ValidationError(
            "Номер месяца должен быть в диапазоне 1..12",
            code="INVALID_MONTH",
        )
    next_year, next_month = (
        (year + 1, 1) if month_number == 12 else (year, month_number + 1)
    )
    return (
        datetime(year, month_number, 1, tzinfo=MOSCOW_TZ),
        datetime(next_year, next_month, 1, tzinfo=MOSCOW_TZ),
    )


def _ensure_not_future(month: str, now: datetime) -> None:
    try:
        year_text, month_text = month.split("-")
        year = int(year_text)
        month_number = int(month_text)
    except (AttributeError, ValueError) as exc:
        raise ValidationError(
            "Месяц должен быть в формате YYYY-MM",
            code="INVALID_MONTH",
        ) from exc
    if not 1 <= month_number <= 12:
        raise ValidationError(
            "Номер месяца должен быть в диапазоне 1..12",
            code="INVALID_MONTH",
        )
    if (year, month_number) > (now.year, now.month):
        raise ValidationError(
            "Отчёт за будущий месяц не поддерживается",
            code="REPORT_PERIOD_IN_FUTURE",
        )
