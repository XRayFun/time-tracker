"""Импорт производственного календаря на год через REST API Time Tracker.

Без ``--apply`` выполняются только загрузка/чтение источника и backend и печать
изменений. Фактическая запись требует явного ``--apply``.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

# PowerShell 5.1 может назначить каналу legacy-кодировку без кириллицы.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from time_tracker.application.production_calendar import (  # noqa: E402
    CalendarImportError,
    apply_import_plan,
    build_import_plan,
    download_consultant_calendar,
    load_calendar_file,
    load_current_year,
)
from time_tracker.ui.api_client import DEFAULT_BASE_URL, ApiClient, ApiClientError  # noqa: E402


def _norm(minutes: int) -> str:
    return f"{minutes // 60} ч {minutes % 60:02d} мин"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, default=date.today().year + 1, help="Год календаря")
    parser.add_argument("--file", type=Path, help="Локальный PDF или HTML Consultant; без него читается сайт")
    parser.add_argument("--apply", action="store_true", help="Применить показанный план (иначе только предпросмотр)")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help=argparse.SUPPRESS)
    parser.add_argument("--runtime-home", type=Path, help="Runtime для поиска data/api-token, например dist")
    parser.add_argument("--timeout", type=float, default=20.0, help="Таймаут загрузки сайта, секунды")
    return parser


def _verify(client: ApiClient, plan) -> None:
    current = {
        item["date"]: item
        for item in load_current_year(client, plan.calendar.year)
    }
    problems = []
    for change in plan.changes:
        iso = change.day.isoformat()
        rule = current.get(iso)
        if not rule:
            problems.append(f"{iso}: дата не прочитана после записи")
            continue
        if (str(rule.get("kind")), int(rule.get("norm_minutes") or 0)) != (
            change.kind,
            change.norm_minutes,
        ):
            problems.append(f"{iso}: правило после записи не совпадает с планом")
        if change.action == "PUT" and (
            str(rule.get("source")) != "OVERRIDE" or (rule.get("comment") or None) != change.comment
        ):
            problems.append(f"{iso}: исключение или комментарий не совпадает с планом")
        if change.action == "DELETE" and str(rule.get("source")) != "TEMPLATE":
            problems.append(f"{iso}: исключение не сброшено")
    if problems:
        raise CalendarImportError("Ошибка контрольного чтения: " + "; ".join(problems[:5]))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.runtime_home:
        os.environ["TIME_TRACKER_HOME"] = str(args.runtime_home.resolve())
    try:
        production = (
            load_calendar_file(args.file, args.year)
            if args.file else download_consultant_calendar(args.year, timeout=args.timeout)
        )
        client = ApiClient(args.base_url)
        current = load_current_year(client, args.year)
        plan = build_import_plan(production, current, client.get_default_settings())
        print(
            f"Источник: {production.source}\n"
            f"{production.year}: рабочих {production.workdays}, выходных {production.days_off}, "
            f"сокращённых {production.shortened_days}"
        )
        for change in plan.changes:
            action = "СБРОС" if change.action == "DELETE" else "ЗАПИСЬ"
            print(
                f"{change.day:%d.%m.%Y}  {action:7}  {change.kind:7}  "
                f"{_norm(change.norm_minutes)}  {change.comment or ''}"
            )
        print(
            f"План: изменить {plan.put_count}, сбросить {plan.delete_count}, "
            f"без изменений {plan.unchanged}. Всего операций: {len(plan.changes)}."
        )
        if not args.apply:
            print("Предпросмотр завершён; данные не изменены. Для записи добавьте --apply.")
            return 0
        apply_import_plan(client, plan)
        _verify(client, plan)
        print(f"Применено и проверено повторным чтением: {len(plan.changes)} изменений.")
        return 0
    except (CalendarImportError, ApiClientError, OSError, ValueError) as exc:
        print(f"Ошибка: {getattr(exc, 'message', exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
