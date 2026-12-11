"""Импорт производственного календаря КонсультантПлюс с предпросмотром.

HTML разбирается по классам ячеек Consultant.ru. Для PDF используются цвета
и координаты текста в фирменной таблице: красная дата — выходной, ``*`` —
сокращение на час. Проверки полноты и опубликованных итогов обязательны.
Записи в приложение выполняет только ``apply_import_plan`` после предпросмотра.
"""

from __future__ import annotations

import calendar as month_calendar
import hashlib
import re
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

CONSULTANT_URL = "https://www.consultant.ru/law/ref/calendar/proizvodstvennye/{year}/"
MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_FILE_BYTES = 25 * 1024 * 1024
WORKDAY = "WORKDAY"
DAY_OFF = "DAY_OFF"

MONTH_NAMES = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
MONTH_NUMBERS = {name.casefold(): index for index, name in enumerate(MONTH_NAMES, 1)}
WEEKDAY_NAMES = (
    "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье",
)


class CalendarImportError(ValueError):
    """Ошибка загрузки, структуры или проверки производственного календаря."""


@dataclass(frozen=True, slots=True)
class ProductionDay:
    day: date
    kind: Literal["WORKDAY", "DAY_OFF"]
    shortened: bool = False

    def __post_init__(self) -> None:
        if self.kind == DAY_OFF and self.shortened:
            raise CalendarImportError(f"{self.day}: выходной не может быть сокращённым рабочим днём")


@dataclass(frozen=True, slots=True)
class ProductionCalendar:
    year: int
    days: tuple[ProductionDay, ...]
    source: str

    @property
    def workdays(self) -> int:
        return sum(day.kind == WORKDAY for day in self.days)

    @property
    def days_off(self) -> int:
        return len(self.days) - self.workdays

    @property
    def shortened_days(self) -> int:
        return sum(day.shortened for day in self.days)


@dataclass(frozen=True, slots=True)
class CalendarChange:
    day: date
    action: Literal["PUT", "DELETE"]
    kind: Literal["WORKDAY", "DAY_OFF"]
    norm_minutes: int
    comment: str | None
    previous: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ImportPlan:
    calendar: ProductionCalendar
    changes: tuple[CalendarChange, ...]
    unchanged: int

    @property
    def put_count(self) -> int:
        return sum(change.action == "PUT" for change in self.changes)

    @property
    def delete_count(self) -> int:
        return sum(change.action == "DELETE" for change in self.changes)


def _validate_complete_calendar(days: list[ProductionDay], year: int, source: str) -> ProductionCalendar:
    expected = {
        date(year, 1, 1) + timedelta(days=offset)
        for offset in range(366 if month_calendar.isleap(year) else 365)
    }
    by_date: dict[date, ProductionDay] = {}
    for day in days:
        if day.day.year != year:
            raise CalendarImportError(f"Дата {day.day} не принадлежит {year} году")
        if day.day in by_date:
            raise CalendarImportError(f"Дата {day.day} встречается в источнике более одного раза")
        by_date[day.day] = day
    missing = sorted(expected - by_date.keys())
    extra = sorted(by_date.keys() - expected)
    if missing or extra:
        details = []
        if missing:
            details.append(f"нет дат: {', '.join(str(item) for item in missing[:5])}")
        if extra:
            details.append(f"лишние даты: {', '.join(str(item) for item in extra[:5])}")
        raise CalendarImportError("Календарь неполный: " + "; ".join(details))
    return ProductionCalendar(year=year, days=tuple(by_date[item] for item in sorted(expected)), source=source)


class _ConsultantHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.days: list[ProductionDay] = []
        self._table_depth = 0
        self._year = 0
        self._month = 0
        self._month_days: list[ProductionDay] = []
        self._in_month_header = False
        self._header_parts: list[str] = []
        self._cell_classes: set[str] = set()
        self._cell_parts: list[str] | None = None

    def handle_data(self, data: str) -> None:
        if self._in_month_header:
            self._header_parts.append(data)
        if self._cell_parts is not None:
            self._cell_parts.append(data)

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = {key.lower(): value or "" for key, value in attrs_list}
        classes = set(attrs.get("class", "").split())
        if tag == "table":
            if self._table_depth:
                self._table_depth += 1
            elif "cal" in classes:
                self._table_depth = 1
                self._month = 0
                self._month_days = []
        if not self._table_depth:
            return
        if tag == "th" and "month" in classes:
            self._in_month_header = True
            self._header_parts = []
        elif tag == "td":
            self._cell_classes = classes
            self._cell_parts = []

    def handle_endtag(self, tag: str) -> None:
        if not self._table_depth:
            return
        if tag == "th" and self._in_month_header:
            name = " ".join("".join(self._header_parts).split()).casefold()
            self._month = MONTH_NUMBERS.get(name, 0)
            self._in_month_header = False
            if not self._month:
                raise CalendarImportError(f"Неизвестный месяц в HTML: {name!r}")
        elif tag == "td" and self._cell_parts is not None:
            self._finish_cell()
        elif tag == "table":
            if self._table_depth == 1:
                if not self._month:
                    raise CalendarImportError("В таблице календаря не найден месяц")
                if self._month_days:
                    self.days.extend(self._month_days)
                self._month_days = []
            self._table_depth -= 1

    def _finish_cell(self) -> None:
        assert self._cell_parts is not None
        text = " ".join("".join(self._cell_parts).replace("\xa0", " ").split())
        classes, self._cell_parts = self._cell_classes, None
        match = re.fullmatch(r"(\d{1,2})(\*)?", text)
        if not match:
            if text and "inactively" not in classes:
                raise CalendarImportError(f"Неизвестная ячейка календаря: {text!r}")
            return
        if not self._month or not self._year:
            raise CalendarImportError("Дата находится вне таблицы месяца")
        try:
            current = date(self._year, self._month, int(match.group(1)))
        except ValueError as exc:
            raise CalendarImportError(f"Некорректная дата в HTML: {text!r}") from exc
        day_off = bool({"holiday", "weekend"} & classes)
        shortened = match.group(2) == "*" or "preholiday" in classes
        self._month_days.append(
            ProductionDay(day=current, kind=DAY_OFF if day_off else WORKDAY, shortened=shortened)
        )


def _plain_html_text(html: str) -> str:
    without_tags = re.sub(r"<[^>]*>", " ", html)
    return " ".join(unescape(without_tags).replace("\xa0", " ").split())


def parse_consultant_html(content: bytes | str, year: int, *, source: str = "Consultant.ru HTML") -> ProductionCalendar:
    """Разобрать страницу календаря и сверить опубликованный итог года."""
    if isinstance(content, bytes):
        try:
            html = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                html = content.decode("cp1251")
            except UnicodeDecodeError as exc:
                raise CalendarImportError("HTML должен быть в UTF-8 или Windows-1251") from exc
    else:
        html = content
    parser = _ConsultantHTMLParser()
    parser._year = year
    try:
        parser.feed(html)
        parser.close()
    except CalendarImportError:
        raise
    except Exception as exc:
        raise CalendarImportError(f"Не удалось разобрать HTML: {exc}") from exc
    text = _plain_html_text(html)
    if not re.search(rf"Производственный календарь на\s+{year}\s+год", text, re.IGNORECASE):
        raise CalendarImportError(f"В HTML не найден заголовок календаря на {year} год")
    result = _validate_complete_calendar(parser.days, year, source)
    totals = re.search(
        rf"Кол-во дней за\s+{year}\s+год\s+календарных\s*[—–-]\s*(\d+)\s+"
        rf"рабочие дни\s*[—–-]\s*(\d+)\s+выходных/праздничных\s*[—–-]\s*(\d+)",
        text,
        re.IGNORECASE,
    )
    if not totals:
        raise CalendarImportError("В HTML не найдены итоговые количества дней для проверки")
    expected = tuple(map(int, totals.groups()))
    actual = (len(result.days), result.workdays, result.days_off)
    if actual != expected:
        raise CalendarImportError(
            f"HTML не прошёл проверку итогов: разобрано {actual}, опубликовано {expected}"
        )
    return result


def _walk_layout(item: Any) -> Iterator[Any]:
    yield item
    for child in getattr(item, "_objs", ()):
        yield from _walk_layout(child)


def _pdf_color_kind(char: Any, current: date) -> Literal["WORKDAY", "DAY_OFF"]:
    color = char.graphicstate.ncolor
    if isinstance(color, (tuple, list)) and len(color) == 3:
        red, green, blue = (float(value) for value in color)
        if red >= 0.75 and green <= 0.25 and blue <= 0.25:
            return DAY_OFF
        if max(red, green, blue) <= 0.1:
            return WORKDAY
    elif isinstance(color, (int, float)):
        if float(color) <= 0.1:
            return WORKDAY
        if float(color) >= 0.75:
            # Алый одноканальный цвет в однотонной схеме не трактуем как статус.
            raise CalendarImportError(f"{current}: неподдерживаемый цвет даты {color}")
    raise CalendarImportError(f"{current}: неподдерживаемый цвет даты {color!r}")


def _pdf_month_days(
    chars: list[Any], *, year: int, month: int, weekday: int
) -> list[ProductionDay]:
    expected = [
        current.day
        for current in (
            date(year, month, day)
            for day in range(1, month_calendar.monthrange(year, month)[1] + 1)
        )
        if current.weekday() == weekday
    ]
    ordered = sorted(chars, key=lambda char: (char.x0, char.x1))
    result: list[ProductionDay] = []
    cursor = 0
    for day_number in expected:
        current = date(year, month, day_number)
        digits = str(day_number)
        glyphs = ordered[cursor : cursor + len(digits)]
        if len(glyphs) != len(digits) or "".join(char.get_text() for char in glyphs) != digits:
            found = "".join(char.get_text() for char in ordered)
            raise CalendarImportError(
                f"{MONTH_NAMES[month - 1]}, {WEEKDAY_NAMES[weekday]}: "
                f"ожидались даты {expected}, в PDF найдено {found!r}"
            )
        cursor += len(digits)
        kinds = {_pdf_color_kind(char, current) for char in glyphs}
        if len(kinds) != 1:
            raise CalendarImportError(f"{current}: цифры даты имеют разные цвета")
        shortened = False
        if cursor < len(ordered) and ordered[cursor].get_text() == "*":
            shortened = True
            cursor += 1
        result.append(ProductionDay(day=current, kind=kinds.pop(), shortened=shortened))
    if cursor != len(ordered):
        raise CalendarImportError(
            f"{MONTH_NAMES[month - 1]}, {WEEKDAY_NAMES[weekday]}: лишние символы в строке PDF"
        )
    return result


def _pdf_month_headers(rects: list[Any]) -> list[tuple[float, list[Any]]]:
    groups: dict[float, list[Any]] = {}
    for rect in rects:
        if rect.width >= 50 and rect.height <= 1:
            groups.setdefault(round(float(rect.y0), 1), []).append(rect)
    candidates = []
    for level, items in groups.items():
        ordered = sorted(items, key=lambda item: item.x0)
        # Первая узкая секция принадлежит колонке названий дней недели.
        if len(ordered) == 7 and ordered[0].x0 < 100:
            ordered = ordered[1:]
        if len(ordered) == 6 and sum(item.width for item in ordered) >= 550:
            candidates.append((level, ordered))
    if len(candidates) != 2:
        raise CalendarImportError(
            "PDF не похож на календарь КонсультантПлюс: ожидались две таблицы по шесть месяцев"
        )
    return sorted(candidates, reverse=True)


def _pdf_validate_totals(page: Any, result: ProductionCalendar) -> None:
    from pdfminer.layout import LTTextLine

    items = list(_walk_layout(page))
    lines = [item for item in items if isinstance(item, LTTextLine)]

    def row_values(label: str) -> tuple[int, int, int]:
        labels = [line for line in lines if line.get_text().strip() == label]
        for label_line in labels:
            y = label_line.y0
            values: dict[int, list[str]] = {0: [], 1: [], 2: []}
            for line in lines:
                text = line.get_text().strip()
                if abs(line.y0 - y) > 1.0 or not text.isdigit():
                    continue
                x = line.x0
                column = 0 if 150 <= x < 205 else 1 if 205 <= x < 255 else 2 if 255 <= x < 300 else -1
                if column >= 0:
                    values[column].append(text)
            if all(values[index] for index in range(3)):
                return tuple(int("".join(values[index])) for index in range(3))  # type: ignore[return-value]
        raise CalendarImportError(f"Не удалось прочитать итоги PDF для строки {label!r}")

    for month, name in enumerate(MONTH_NAMES, 1):
        actual_days = [day for day in result.days if day.day.month == month]
        actual = (
            len(actual_days),
            sum(day.kind == WORKDAY for day in actual_days),
            sum(day.kind == DAY_OFF for day in actual_days),
        )
        published = row_values(name)
        if actual != published:
            raise CalendarImportError(
                f"PDF не прошёл проверку {name}: разобрано {actual}, опубликовано {published}"
            )
    actual_year = (len(result.days), result.workdays, result.days_off)
    published_year = row_values(f"{result.year} год")
    if actual_year != published_year:
        raise CalendarImportError(
            f"PDF не прошёл итоговую проверку: разобрано {actual_year}, опубликовано {published_year}"
        )


def parse_consultant_pdf(content: bytes, year: int, *, source: str = "Consultant PDF") -> ProductionCalendar:
    """Разобрать фирменный PDF, включая красные выходные и звёздочки."""
    if not content.startswith(b"%PDF-"):
        raise CalendarImportError("Файл не является PDF")
    try:
        from pdfminer.high_level import extract_pages
        from pdfminer.layout import LTChar, LTRect, LTTextContainer
    except ImportError as exc:  # pragma: no cover - зависимость входит в проект
        raise CalendarImportError("Для импорта PDF установите зависимость pdfminer.six") from exc
    try:
        pages = list(extract_pages(BytesIO(content), page_numbers=[0, 1], maxpages=2))
    except Exception as exc:
        raise CalendarImportError(f"Не удалось прочитать PDF: {exc}") from exc
    if len(pages) < 2:
        raise CalendarImportError("PDF должен содержать календарную таблицу и страницу годовых итогов")
    first_items = list(_walk_layout(pages[0]))
    plain_text = " ".join(
        item.get_text() for item in first_items if isinstance(item, LTTextContainer)
    )
    plain_text = " ".join(plain_text.split())
    heading = re.search(r"ПРОИЗВОДСТВЕННЫЙ\s+КАЛЕНДАРЬ\s+НА\s+(\d{4})\s+ГОД", plain_text, re.IGNORECASE)
    if not heading:
        raise CalendarImportError("В PDF не найден заголовок производственного календаря")
    if int(heading.group(1)) != year:
        raise CalendarImportError(f"PDF содержит календарь на {heading.group(1)}, а не на {year} год")

    chars = [item for item in first_items if isinstance(item, LTChar)]
    rects = [item for item in first_items if isinstance(item, LTRect)]
    days: list[ProductionDay] = []
    for half, (_level, month_rects) in enumerate(_pdf_month_headers(rects)):
        for column, month_rect in enumerate(month_rects):
            month = half * 6 + column + 1
            # Горизонтальные линии в этом PDF проведены не через всю таблицу.
            # Границы семи строк надёжнее получить из левой вертикали месяца.
            verticals = [
                rect for rect in rects
                if rect.width <= 1 and 10 < rect.height < 25
                and abs(rect.x1 - month_rect.x0) <= 0.2
                and month_rect.y0 - 170 <= rect.y0 < rect.y1 < month_rect.y0 - 1
            ]
            day_levels = sorted(
                {
                    coordinate
                    for rect in verticals
                    for coordinate in (round(float(rect.y0), 2), round(float(rect.y1), 2))
                },
                reverse=True,
            )
            if len(day_levels) < 8:
                raise CalendarImportError(f"В PDF не найдена полная сетка месяца {MONTH_NAMES[month - 1]}")
            levels = [round(float(month_rect.y0), 2), *day_levels[:8]]
            for weekday in range(7):
                upper, lower = levels[weekday + 1], levels[weekday + 2]
                cell_chars = [
                    char for char in chars
                    if char.get_text().isdigit() or char.get_text() == "*"
                ]
                cell_chars = [
                    char for char in cell_chars
                    if month_rect.x0 - 0.2 <= char.x0 and char.x1 <= month_rect.x1 + 0.2
                    and lower - 0.2 <= char.y0 < upper - 0.2
                ]
                days.extend(_pdf_month_days(cell_chars, year=year, month=month, weekday=weekday))
    result = _validate_complete_calendar(days, year, source)
    _pdf_validate_totals(pages[1], result)
    return result


def parse_calendar_content(content: bytes, year: int, *, source: str) -> ProductionCalendar:
    if content.startswith(b"%PDF-"):
        return parse_consultant_pdf(content, year, source=source)
    return parse_consultant_html(content, year, source=source)


def load_calendar_file(path: str | Path, year: int) -> ProductionCalendar:
    file_path = Path(path)
    try:
        size = file_path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise CalendarImportError(f"Файл больше {MAX_FILE_BYTES // (1024 * 1024)} МБ")
        content = file_path.read_bytes()
    except CalendarImportError:
        raise
    except OSError as exc:
        raise CalendarImportError(f"Не удалось прочитать файл {file_path}: {exc}") from exc
    return parse_calendar_content(content, year, source=str(file_path))


def download_consultant_calendar(year: int, *, timeout: float = 20.0) -> ProductionCalendar:
    """Скачать только публичную HTML-страницу; куки и данные приложения не отправляются."""
    url = CONSULTANT_URL.format(year=year)
    request = urllib.request.Request(
        url,
        headers={"Accept": "text/html", "User-Agent": "TimeTracker-ProductionCalendar/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content = response.read(MAX_HTML_BYTES + 1)
    except (urllib.error.URLError, OSError) as exc:
        raise CalendarImportError(f"Не удалось загрузить {url}: {exc}") from exc
    if len(content) > MAX_HTML_BYTES:
        raise CalendarImportError("Страница Consultant.ru слишком большая для безопасного разбора")
    return parse_consultant_html(content, year, source=url)


def _template_days(schedule: dict[str, Any]) -> dict[int, tuple[str, int]]:
    raw_days = schedule.get("days") or []
    result: dict[int, tuple[str, int]] = {}
    for item in raw_days:
        weekday = int(item["weekday"])
        kind = str(item["kind"])
        norm = int(item["norm_minutes"])
        if weekday in result or kind not in (WORKDAY, DAY_OFF):
            raise CalendarImportError("Профиль содержит некорректные дни недели")
        if norm < 0 or (kind == WORKDAY and norm == 0) or (kind == DAY_OFF and norm != 0):
            raise CalendarImportError("Профиль содержит некорректную норму дня")
        result[weekday] = (kind, norm)
    if set(result) != set(range(7)):
        raise CalendarImportError("Для расчёта импорта нужен профиль всех семи дней недели")
    return result


def build_import_plan(
    production: ProductionCalendar,
    current_rules: list[dict[str, Any]],
    settings: dict[str, Any],
) -> ImportPlan:
    """Сравнить источник с шаблоном и существующими исключениями, ничего не записывая."""
    schedule = settings.get("schedule") if isinstance(settings.get("schedule"), dict) else settings
    template = _template_days(schedule)
    norms = [norm for kind, norm in template.values() if kind == WORKDAY]
    if not norms:
        raise CalendarImportError("В профиле нет рабочих дней для расчёта нормы")
    # Рабочий день на шаблонном выходном получает наиболее типичную норму профиля.
    frequency = Counter(norms)
    usual_norm = max(frequency, key=lambda value: (frequency[value], -value))
    current_by_date = {
        str(rule["date"]): rule for rule in current_rules if isinstance(rule, dict) and rule.get("date")
    }
    changes: list[CalendarChange] = []
    unchanged = 0
    for production_day in production.days:
        iso = production_day.day.isoformat()
        previous = current_by_date.get(
            iso,
            {
                "date": iso,
                "kind": template[production_day.day.weekday()][0],
                "norm_minutes": template[production_day.day.weekday()][1],
                "comment": None,
                "source": "TEMPLATE",
            },
        )
        template_kind, template_norm = template[production_day.day.weekday()]
        if production_day.kind == DAY_OFF:
            kind, norm, comment = DAY_OFF, 0, f"Производственный календарь {production.year}: выходной/праздничный день"
        else:
            kind = WORKDAY
            norm = template_norm if template_kind == WORKDAY else usual_norm
            comment = f"Производственный календарь {production.year}: рабочий день"
            if production_day.shortened:
                if norm <= 60:
                    raise CalendarImportError(
                        f"{iso}: норма {norm} мин не позволяет сократить предпраздничный день на час"
                    )
                norm -= 60
                comment = f"Производственный календарь {production.year}: сокращённый на 1 час рабочий день"
        previous_source = str(previous.get("source") or "TEMPLATE")
        same_as_template = (kind, norm) == (template_kind, template_norm)
        if same_as_template:
            if previous_source == "OVERRIDE":
                changes.append(
                    CalendarChange(production_day.day, "DELETE", kind, norm, None, dict(previous))
                )
            else:
                unchanged += 1
            continue
        if (
            previous_source == "OVERRIDE"
            and str(previous.get("kind")) == kind
            and int(previous.get("norm_minutes") or 0) == norm
            and (previous.get("comment") or None) == comment
        ):
            unchanged += 1
            continue
        changes.append(CalendarChange(production_day.day, "PUT", kind, norm, comment, dict(previous)))
    return ImportPlan(calendar=production, changes=tuple(changes), unchanged=unchanged)


def _import_key(change: CalendarChange, year: int) -> str:
    identity = f"production-calendar-v1|{year}|{change.day}|{change.kind}|{change.norm_minutes}|{change.comment or ''}"
    return "production-calendar-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def apply_import_plan(
    client: Any,
    plan: ImportPlan,
    *,
    on_applied: Callable[[int], None] | None = None,
) -> int:
    """Последовательно применить подтверждённый план через обычный REST API."""
    applied = 0
    for change in plan.changes:
        iso = change.day.isoformat()
        if change.action == "PUT":
            client.put_calendar_day(
                iso,
                change.kind,
                change.norm_minutes,
                change.comment,
                idempotency_key=_import_key(change, plan.calendar.year),
            )
        else:
            client.delete_calendar_day(iso)
        applied += 1
        if on_applied is not None:
            on_applied(applied)
    return applied


def load_current_year(client: Any, year: int) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    for month in range(1, 13):
        rules.extend(client.calendar_days(f"{year:04d}-{month:02d}"))
    return rules
