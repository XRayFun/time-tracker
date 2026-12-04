from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "import_google_month.py"
SPEC = importlib.util.spec_from_file_location("import_google_month", MODULE_PATH)
importer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = importer
assert SPEC.loader is not None
SPEC.loader.exec_module(importer)


def sheet_rows(duration_7="9:45", zero_leave=False):
    rows = [["" for _ in range(27)] for _ in range(31)]
    for column, day, start, end, worked in (
        (2, 6, "09:00", "18:00", "8:00"),
        (5, 7, "09:00", "19:45", duration_7),
        (8, 8, "FALSE", "FALSE", ""),
        (11, 9, "FALSE", "FALSE", ""),
        (14, 10, "FALSE", "FALSE", ""),
        (17, 11, "FALSE", "FALSE", ""),
        (20, 12, "FALSE", "FALSE", ""),
    ):
        rows[8][column - 1] = str(day)
        rows[10][column - 1] = start
        rows[10][column] = end
        rows[10][column + 1] = worked
    if zero_leave:
        rows[8][7] = "8"
        rows[10][7:10] = ["0:00", "00:00", "0:00"]
    return rows


class FakeApiClient:
    def __init__(self, items=None):
        self.items = list(items or [])
        self.created_keys = []
        self.calendar_rules = {}
        self.calendar_updates = []

    def list_intervals(self, **_kwargs):
        return {"items": list(self.items), "total": len(self.items), "limit": 500, "offset": 0}

    def create_interval(self, start_at, end_at, *, idempotency_key=None):
        duration = int(
            (
                datetime.fromisoformat(end_at) - datetime.fromisoformat(start_at)
            ).total_seconds()
        )
        item = {
            "id": len(self.items) + 1,
            "start_at": start_at,
            "end_at": end_at,
            "duration_seconds": duration,
            "active": False,
            "version": 1,
            "deleted_at": None,
        }
        self.items.append(item)
        self.created_keys.append(idempotency_key)
        return dict(item)

    def update_interval(self, interval_id, version, *, start_at=None, end_at=None, idempotency_key=None):
        item = next(item for item in self.items if item["id"] == interval_id)
        assert item["version"] == version
        if start_at is not None:
            item["start_at"] = start_at
        if end_at is not None:
            item["end_at"] = end_at
        item["version"] += 1
        item["duration_seconds"] = int(
            (
                datetime.fromisoformat(item["end_at"])
                - datetime.fromisoformat(item["start_at"])
            ).total_seconds()
        )
        self.created_keys.append(idempotency_key)
        return dict(item)

    def calendar_days(self, month):
        return [dict(rule) for rule in self.calendar_rules.values()]

    def put_calendar_day(self, day, kind, norm_minutes, comment=None, *, idempotency_key=None):
        self.calendar_rules[day] = {
            "date": day,
            "kind": kind,
            "norm_minutes": norm_minutes,
            "comment": comment,
            "source": "OVERRIDE",
        }
        self.calendar_updates.append((day, kind, norm_minutes, comment, idempotency_key))
        return dict(self.calendar_rules[day])


def intervals():
    return importer.parse_month_sheet(sheet_rows(), "04.2026")


def test_april_grid_preserves_original_times_and_verifies_lunch_once():
    parsed = intervals()
    assert [item.day.isoformat() for item in parsed] == ["2026-04-06", "2026-04-07"]
    assert parsed[0].tracked_seconds == 9 * 3600
    assert parsed[0].expected_work_seconds == 8 * 3600
    assert parsed[1].expected_work_seconds == 9 * 3600 + 45 * 60
    assert parsed[0].key == (
        "2026-04-06T09:00:00+03:00",
        "2026-04-06T18:00:00+03:00",
    )
    assert sum(item.expected_work_seconds for item in parsed) == 17 * 3600 + 45 * 60
    segments = importer.expand_sourced(parsed)
    assert [segment.key for segment in segments[:2]] == [
        ("2026-04-06T09:00:00+03:00", "2026-04-06T13:00:00+03:00"),
        ("2026-04-06T14:00:00+03:00", "2026-04-06T18:00:00+03:00"),
    ]
    assert [segment.tracked_seconds for segment in segments] == [
        4 * 3600,
        4 * 3600,
        4 * 3600,
        5 * 3600 + 45 * 60,
    ]


def test_explicit_no_lunch_date_preserves_one_continuous_interval():
    rows = sheet_rows()
    rows[10][3] = "9:00"
    source = importer.parse_month_sheet(rows, "04.2026", no_lunch_dates=[6])
    segments = importer.expand_sourced(source)
    assert source[0].expected_work_seconds == 9 * 3600
    assert source[0].deduct_lunch is False
    assert source[1].deduct_lunch is True
    assert [segment.day for segment in segments] == [
        importer.date(2026, 4, 6),
        importer.date(2026, 4, 7),
        importer.date(2026, 4, 7),
    ]
    assert segments[0].key == (
        "2026-04-06T09:00:00+03:00",
        "2026-04-06T18:00:00+03:00",
    )


def test_force_lunch_date_allows_confirmed_sheet_duration_override():
    rows = sheet_rows(duration_7="10:00")
    source = importer.parse_month_sheet(rows, "04.2026", force_lunch_dates=[7])
    assert source[1].expected_work_seconds == 9 * 3600 + 45 * 60
    assert source[1].sheet_duration_seconds == 10 * 3600
    assert source[1].sheet_duration_overridden is True
    assert sum(segment.tracked_seconds for segment in importer.expand_sourced(source)) == 17 * 3600 + 45 * 60

    with pytest.raises(importer.ImportDataError, match="конфликтуют"):
        importer.parse_month_sheet(
            sheet_rows(),
            "04.2026",
            no_lunch_dates=[6],
            force_lunch_dates=[6],
        )


def test_source_duration_must_match_start_end_minus_one_hour():
    rows = sheet_rows(duration_7="8:45")
    with pytest.raises(importer.ImportDataError, match="end−start−обед"):
        importer.parse_month_sheet(rows, "04.2026")


def test_partial_start_end_pair_is_rejected():
    rows = sheet_rows()
    rows[10][5] = "FALSE"
    with pytest.raises(importer.ImportDataError, match="неполная"):
        importer.parse_month_sheet(rows, "04.2026")


def test_zero_duration_leave_creates_no_interval_and_returns_its_date():
    rows = sheet_rows(zero_leave=True)
    source = importer.parse_month_sheet(rows, "04.2026")
    assert len(source) == 2
    assert all(interval.day.day != 8 for interval in source)
    assert importer.zero_duration_leave_days(rows, "04.2026") == [
        importer.date(2026, 4, 8)
    ]


def test_explicit_day_off_is_idempotent_and_does_not_change_other_days():
    client = FakeApiClient()
    client.calendar_rules["2026-06-12"] = {
        "date": "2026-06-12",
        "kind": "WORKDAY",
        "norm_minutes": 405,
        "source": "TEMPLATE",
    }
    client.calendar_rules["2026-06-22"] = {
        "date": "2026-06-22",
        "kind": "WORKDAY",
        "norm_minutes": 480,
        "source": "TEMPLATE",
    }
    instruction = importer.DayOffInstruction(
        day=importer.date(2026, 6, 12), comment="Выходной"
    )
    assert importer.apply_day_offs(client, "06.2026", [instruction]) == 1
    assert client.calendar_rules["2026-06-12"]["kind"] == "DAY_OFF"
    assert client.calendar_rules["2026-06-12"]["norm_minutes"] == 0
    assert client.calendar_rules["2026-06-22"]["norm_minutes"] == 480
    assert len(client.calendar_updates) == 1
    assert importer.apply_day_offs(client, "06.2026", [instruction]) == 0
    assert len(client.calendar_updates) == 1


def test_partial_lunch_overlap_subtracts_only_actual_break_duration():
    rows = sheet_rows()
    rows[10][4:7] = ["13:30", "18:10", "4:10"]
    source = importer.parse_month_sheet(rows, "04.2026")
    segments = importer.expand_sourced(source[1:2])
    assert source[1].expected_work_seconds == 4 * 3600 + 10 * 60
    assert len(segments) == 1
    assert segments[0].key == (
        "2026-04-07T14:00:00+03:00",
        "2026-04-07T18:10:00+03:00",
    )


def test_shift_entirely_outside_lunch_is_continuous():
    rows = sheet_rows()
    rows[10][4:7] = ["15:00", "18:00", "3:00"]
    source = importer.parse_month_sheet(rows, "04.2026")
    segments = importer.expand_sourced(source[1:2])
    assert source[1].expected_work_seconds == 3 * 3600
    assert len(segments) == 1
    assert segments[0].key == (
        "2026-04-07T15:00:00+03:00",
        "2026-04-07T18:00:00+03:00",
    )


def test_night_shift_uses_next_matching_lunch_in_moscow_time():
    rows = sheet_rows()
    rows[10][1:4] = ["22:00", "16:00", "17:00"]
    parsed = importer.parse_month_sheet(rows, "04.2026")
    assert parsed[0].start_at.isoformat() == "2026-04-06T22:00:00+03:00"
    assert parsed[0].end_at.isoformat() == "2026-04-07T16:00:00+03:00"
    segments = importer.expand_sourced([parsed[0]])
    assert segments[0].key == (
        "2026-04-06T22:00:00+03:00",
        "2026-04-07T13:00:00+03:00",
    )
    assert segments[1].key == (
        "2026-04-07T14:00:00+03:00",
        "2026-04-07T16:00:00+03:00",
    )
    assert parsed[0].expected_work_seconds == 17 * 3600


def test_matching_interval_is_skipped_and_repeat_is_idempotent():
    source = intervals()
    segments = importer.expand_sourced(source)
    client = FakeApiClient()
    importer.apply_import(
        client,
        importer.make_plan(client, "04.2026", segments[:2]),
        spreadsheet_id=importer.SPREADSHEET_ID,
        month="04.2026",
    )
    created_keys = list(client.created_keys)
    assert len(created_keys) == 2
    assert all(key.startswith("sheets-import-") for key in created_keys)

    plan = importer.make_plan(client, "04.2026", segments)
    assert len(plan.already_present) == 2
    assert len(plan.to_create) == 2
    importer.apply_import(
        client,
        plan,
        spreadsheet_id=importer.SPREADSHEET_ID,
        month="04.2026",
    )
    assert len(client.items) == 4
    assert importer.verify_import(client, source) == (
        17 * 3600 + 45 * 60,
        17 * 3600 + 45 * 60,
    )

    repeat = importer.make_plan(client, "04.2026", segments)
    assert repeat.to_create == []
    assert len(repeat.already_present) == 4
    count = len(client.items)
    assert importer.apply_import(
        client,
        repeat,
        spreadsheet_id=importer.SPREADSHEET_ID,
        month="04.2026",
    ) == 0
    assert len(client.items) == count


def test_overlap_aborts_whole_plan_before_first_write():
    source = intervals()
    client = FakeApiClient([
        {
            "id": 99,
            "start_at": "2026-04-06T09:30:00+03:00",
            "end_at": "2026-04-06T10:00:00+03:00",
            "duration_seconds": 1800,
        }
    ])
    with pytest.raises(importer.ImportDataError, match="ничего не записано"):
        importer.make_plan(client, "04.2026", importer.expand_sourced(source))
    assert client.created_keys == []


def test_legacy_continuous_records_are_shortened_before_adding_second_segments():
    source = intervals()
    client = FakeApiClient([
        {
            "id": index + 1,
            "start_at": interval.key[0],
            "end_at": interval.key[1],
            "duration_seconds": interval.tracked_seconds,
            "active": False,
            "version": 1,
            "deleted_at": None,
        }
        for index, interval in enumerate(source)
    ])
    original_end_times = [item["end_at"] for item in client.items]
    assert importer.split_existing_continuous(client, "04.2026", source, apply=False) == 2
    assert [item["end_at"] for item in client.items] == original_end_times

    assert importer.split_existing_continuous(client, "04.2026", source, apply=True) == 2
    assert [item["end_at"] for item in client.items] == [
        "2026-04-06T13:00:00+03:00",
        "2026-04-07T13:00:00+03:00",
    ]
    assert [item["version"] for item in client.items] == [2, 2]

    plan = importer.make_plan(client, "04.2026", importer.expand_sourced(source))
    assert len(plan.already_present) == 2
    assert len(plan.to_create) == 2
    importer.apply_import(
        client,
        plan,
        spreadsheet_id=importer.SPREADSHEET_ID,
        month="04.2026",
    )
    assert importer.verify_import(client, source) == (
        17 * 3600 + 45 * 60,
        17 * 3600 + 45 * 60,
    )
    assert len(client.items) == 4
    assert importer.split_existing_continuous(client, "04.2026", source, apply=True) == 0
