"""Тесты записи файлов отчётов без перезаписи (TZ.md §14.3, AC-13/15)."""

from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest

from time_tracker.domain.errors import ValidationError
from time_tracker.domain.time import MOSCOW_OFFSET, FrozenClock
from time_tracker.reporting.files import FileReportWriter

TZ = timezone(MOSCOW_OFFSET)


def moscow_moment(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 12, 13, hour, minute, second, tzinfo=TZ)


class TestFileReportWriter:
    def test_writes_utf8_file_with_canonical_name(self, tmp_path):
        writer = FileReportWriter(tmp_path)
        path = writer.write("2026-12", "# Отчёт", now=moscow_moment(18, 30))
        assert path == tmp_path / "work-time-2026-12.md"
        assert path.read_text(encoding="utf-8") == "# Отчёт"

    def test_second_write_uses_moscow_time_suffix(self, tmp_path):
        writer = FileReportWriter(tmp_path)
        first = writer.write("2026-12", "a", now=moscow_moment(18, 30))
        second = writer.write("2026-12", "b", now=moscow_moment(18, 31))
        assert first.name == "work-time-2026-12.md"
        assert second.name == "work-time-2026-12_183100.md"
        assert second.read_text(encoding="utf-8") == "b"

    def test_same_second_collision_uses_ordinal_suffixes(self, tmp_path):
        writer = FileReportWriter(tmp_path)
        moment = moscow_moment(18, 30)
        first = writer.write("2026-12", "a", now=moment)
        second = writer.write("2026-12", "b", now=moment)
        third = writer.write("2026-12", "c", now=moment)
        assert [p.name for p in (first, second, third)] == [
            "work-time-2026-12.md",
            "work-time-2026-12_183000.md",
            "work-time-2026-12_183000_01.md",
        ]
        assert first.read_text(encoding="utf-8") == "a"
        assert second.read_text(encoding="utf-8") == "b"
        assert third.read_text(encoding="utf-8") == "c"

    def test_existing_files_never_overwritten(self, tmp_path):
        base = tmp_path / "work-time-2026-12.md"
        base.write_text("original", encoding="utf-8")
        (tmp_path / "work-time-2026-12_183000.md").write_text(
            "suffixed", encoding="utf-8"
        )
        (tmp_path / "work-time-2026-12_183000_01.md").write_text(
            "ordinal", encoding="utf-8"
        )
        writer = FileReportWriter(tmp_path)
        path = writer.write("2026-12", "new", now=moscow_moment(18, 30))
        assert path.name == "work-time-2026-12_183000_02.md"
        assert base.read_text(encoding="utf-8") == "original"

    def test_invalid_month_rejected(self, tmp_path):
        writer = FileReportWriter(tmp_path)
        with pytest.raises(ValidationError) as exc:
            writer.write("2026-13", "x", now=moscow_moment(18, 30))
        assert exc.value.code == "INVALID_MONTH"
        assert list(tmp_path.iterdir()) == []

    def test_creates_missing_directory(self, tmp_path):
        target = tmp_path / "reports"
        writer = FileReportWriter(target)
        path = writer.write("2026-12", "x", now=moscow_moment(18, 30))
        assert path.parent == target
        assert path.exists()

    def test_thread_race_produces_distinct_files(self, tmp_path):
        writer = FileReportWriter(tmp_path)
        moment = moscow_moment(18, 30)
        results: list = []
        errors: list = []
        lock = threading.Lock()

        def worker(index: int) -> None:
            try:
                path = writer.write("2026-12", f"content-{index}", now=moment)
                with lock:
                    results.append(path.name)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(index,)) for index in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert sorted(results) == sorted(
            ["work-time-2026-12.md"]
            + ["work-time-2026-12_183000.md"]
            + [f"work-time-2026-12_183000_{index:02d}.md" for index in range(1, 7)]
        )
        assert len(list(tmp_path.iterdir())) == 8
        assert (tmp_path / "work-time-2026-12.md").read_text(
            encoding="utf-8"
        ) == "content-0"
