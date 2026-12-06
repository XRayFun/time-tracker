from __future__ import annotations

import importlib.util
import sys
from datetime import time
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "import_google_month.py"
SPEC = importlib.util.spec_from_file_location("import_google_month", MODULE_PATH)
importer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = importer
assert SPEC.loader is not None
SPEC.loader.exec_module(importer)


def sheet_rows(day=6, start="09:00", end="18:00", worked="8:00"):
    rows = [["" for _ in range(27)] for _ in range(31)]
    rows[8][1] = str(day)
    rows[10][1:4] = [start, end, worked]
    return rows


def settings_client(schedule=None, error=None):
    class Stub:
        def get_default_settings(self):
            if error is not None:
                raise error
            return {"schedule": schedule, "version": 1, "updated_at": "2026-04-01T00:00:00+03:00"}

    return Stub()


def test_profile_lunch_changes_deduction_only_for_selected_configuration():
    # Одинаковые метки листа 09:00–18:00; ячейка длительности отражает правило.
    legacy = importer.parse_month_sheet(sheet_rows(worked="8:00"), "04.2026")
    profile = importer.parse_month_sheet(
        sheet_rows(worked="8:30"), "04.2026", lunch_start=time(12), lunch_end=time(12, 30)
    )
    assert legacy[0].expected_work_seconds == 8 * 3600  # прежнее поведение 13–14
    assert profile[0].expected_work_seconds == 8 * 3600 + 30 * 60
    # Метки времени листа не переписываются — меняется только вычет обеда.
    assert profile[0].key == legacy[0].key

    # Лист под legacy-правило (8:00) при профиле 12:00–12:30 не проходит проверку.
    with pytest.raises(importer.ImportDataError, match="end−start−обед"):
        importer.parse_month_sheet(
            sheet_rows(), "04.2026", lunch_start=time(12), lunch_end=time(12, 30)
        )


def test_partial_overlap_with_short_break_12_00_12_30():
    rows = sheet_rows(day=7, start="11:45", end="14:00", worked="1:45")
    source = importer.parse_month_sheet(
        rows, "04.2026", lunch_start=time(12), lunch_end=time(12, 30)
    )
    assert source[0].expected_work_seconds == 1 * 3600 + 45 * 60
    segments = importer.expand_sourced(
        source, lunch_start=time(12), lunch_end=time(12, 30)
    )
    assert [segment.key for segment in segments] == [
        ("2026-04-07T11:45:00+03:00", "2026-04-07T12:00:00+03:00"),
        ("2026-04-07T12:30:00+03:00", "2026-04-07T14:00:00+03:00"),
    ]


def test_multi_hour_break_splits_once_and_subtracts_full_overlap():
    rows = sheet_rows(day=7, start="09:00", end="18:00", worked="7:00")
    source = importer.parse_month_sheet(
        rows, "04.2026", lunch_start=time(12), lunch_end=time(14)
    )
    assert source[0].expected_work_seconds == 7 * 3600
    segments = importer.expand_sourced(
        source, lunch_start=time(12), lunch_end=time(14)
    )
    assert [segment.key for segment in segments] == [
        ("2026-04-07T09:00:00+03:00", "2026-04-07T12:00:00+03:00"),
        ("2026-04-07T14:00:00+03:00", "2026-04-07T18:00:00+03:00"),
    ]


def test_no_lunch_date_stays_continuous_and_ignores_profile():
    rows = sheet_rows(worked="9:00")
    source = importer.parse_month_sheet(
        rows,
        "04.2026",
        no_lunch_dates=[6],
        lunch_start=time(12),
        lunch_end=time(12, 30),
    )
    segments = importer.expand_sourced(
        source, lunch_start=time(12), lunch_end=time(12, 30)
    )
    assert source[0].deduct_lunch is False
    assert source[0].expected_work_seconds == 9 * 3600
    assert len(segments) == 1
    assert segments[0].key == (
        "2026-04-06T09:00:00+03:00",
        "2026-04-06T18:00:00+03:00",
    )


def test_night_shift_uses_profile_lunch_on_next_day():
    rows = sheet_rows(day=6, start="22:00", end="16:00", worked="17:30")
    source = importer.parse_month_sheet(
        rows, "04.2026", lunch_start=time(12), lunch_end=time(12, 30)
    )
    segments = importer.expand_sourced(
        source, lunch_start=time(12), lunch_end=time(12, 30)
    )
    assert source[0].expected_work_seconds == 17 * 3600 + 30 * 60
    assert [segment.key for segment in segments] == [
        ("2026-04-06T22:00:00+03:00", "2026-04-07T12:00:00+03:00"),
        ("2026-04-07T12:30:00+03:00", "2026-04-07T16:00:00+03:00"),
    ]


def test_empty_lunch_range_is_rejected_not_treated_as_zero_deduction():
    with pytest.raises(importer.ImportDataError, match="пуст"):
        importer.parse_month_sheet(
            sheet_rows(), "04.2026", lunch_start=time(13), lunch_end=time(13)
        )


def test_lunch_across_midnight_is_rejected_safely():
    with pytest.raises(importer.ImportDataError, match="полночь"):
        importer.parse_month_sheet(
            sheet_rows(), "04.2026", lunch_start=time(23), lunch_end=time(0, 30)
        )


def test_default_lunch_window_reads_profile_via_parse_wall_time():
    client = settings_client({"lunch_start": "12:00:00", "lunch_end": "12:30:00"})
    assert importer._default_lunch_window(client) == (time(12), time(12, 30))


def test_default_lunch_window_falls_back_to_legacy_without_settings():
    legacy = (importer.LEGACY_LUNCH_START, importer.LEGACY_LUNCH_END)
    assert importer._default_lunch_window(settings_client(error=RuntimeError("404"))) == legacy
    assert importer._default_lunch_window(settings_client(schedule=None)) == legacy


def test_default_lunch_window_explicitly_reports_empty_profile_lunch():
    client = settings_client({"lunch_start": "13:00:00", "lunch_end": "13:00:00"})
    with pytest.raises(importer.ImportDataError, match="пустой обед"):
        importer._default_lunch_window(client)


def test_profile_import_plan_is_idempotent_on_repeat():
    source = importer.parse_month_sheet(
        sheet_rows(worked="8:30"), "04.2026", lunch_start=time(12), lunch_end=time(12, 30)
    )
    segments = importer.expand_sourced(source, time(12), time(12, 30))
    client = settings_client({"lunch_start": "12:00:00", "lunch_end": "12:30:00"})
    client.items = []
    client.created_keys = []
    client.list_intervals = lambda **_kwargs: {
        "items": list(client.items), "total": len(client.items), "limit": 500, "offset": 0
    }
    client.create_interval = lambda start_at, end_at, *, idempotency_key=None: (
        client.items.append(
            {
                "id": len(client.items) + 1,
                "start_at": start_at,
                "end_at": end_at,
                "duration_seconds": 0,
            }
        ),
        client.created_keys.append(idempotency_key),
    )[0]

    plan = importer.make_plan(client, "04.2026", segments)
    assert len(plan.to_create) == 2
    importer.apply_import(client, plan, spreadsheet_id=importer.SPREADSHEET_ID, month="04.2026")
    count = len(client.items)
    repeat = importer.make_plan(client, "04.2026", segments)
    assert repeat.to_create == []
    assert len(repeat.already_present) == 2
    assert importer.apply_import(
        client, repeat, spreadsheet_id=importer.SPREADSHEET_ID, month="04.2026"
    ) == 0
    assert len(client.items) == count
