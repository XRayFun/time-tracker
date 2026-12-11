"""Приёмочные сквозные сценарии AC-01..18 (TZ.md §17.4) против собранного API.

Запуск против фактической фабрики приложения (create_app(repository=...,
clock=..., token=..., project_dir=...)) с SQLiteRepository во временном
каталоге и FrozenClock. GUI не используется; расчётная модель сравнивается
через ReportService (тот же генератор, что и GUI по TZ §14.4).
"""

from __future__ import annotations

import importlib
import inspect
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from time_tracker.application.reporting import ReportService
from time_tracker.domain.time import FrozenClock
from time_tracker.storage.backups import BackupManager
from time_tracker.storage.repository import SQLiteRepository

pytestmark = [pytest.mark.acceptance, pytest.mark.integration]

TOKEN = "acceptance-token"

FACTORY_CANDIDATES = (
    "time_tracker.api.app",
    "time_tracker.api.main",
    "time_tracker.api.routes",
    "time_tracker.api.server",
    "time_tracker.api.__main__",
    "time_tracker.api",
)

BASE = "/api/v1"


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _import_create_app():
    errors = []
    for module_name in FACTORY_CANDIDATES:
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            errors.append(f"{module_name}: {exc}")
            continue
        factory = getattr(module, "create_app", None)
        if factory is not None:
            return factory
    pytest.skip("create_app ещё не доступна: " + "; ".join(errors))


def _build_app(repository, clock, project_dir):
    """Вызов create_app, адаптирующий ТОЛЬКО аргументы к фактической сигнатуре."""
    factory = _import_create_app()
    desired = {
        "repository": repository,
        "clock": clock,
        "token": TOKEN,
        "project_dir": project_dir,
    }
    try:
        return factory(**desired)
    except TypeError:
        accepted = set(inspect.signature(factory).parameters)
        return factory(**{k: v for k, v in desired.items() if k in accepted})


def _moscow(value: str | None) -> str:
    assert value is not None
    assert value.endswith("+03:00"), value
    datetime.fromisoformat(value)
    return value


def _make_repo(db_path, clock, project_dir) -> SQLiteRepository:
    repo = SQLiteRepository(
        db_path,
        now=clock.now,
        backup_dir=project_dir / "data" / "backups",
    )
    repo.initialize()
    return repo


@pytest.fixture
def env(tmp_path):
    """Приложение на временном SQLite с замороженными часами 03.12.2026 12:00."""
    clock = FrozenClock(_dt("2026-12-31T12:00:00+03:00"))
    db_path = tmp_path / "data" / "time-tracker.db"
    repo = _make_repo(db_path, clock, tmp_path)
    app = _build_app(repository=repo, clock=clock, project_dir=tmp_path)
    client = TestClient(app, headers={"Host": "127.0.0.1", "Authorization": f"Bearer {TOKEN}"})
    try:
        yield SimpleNamespace(
            tmp_path=tmp_path,
            db_path=db_path,
            clock=clock,
            repo=repo,
            client=client,
        )
    finally:
        repo.close()


def _reopen(namespace, clock: FrozenClock):
    """Переоткрыть хранилище тем же файлом БД под новыми часами (AC-08/09/10)."""
    namespace.repo.close()
    repo = _make_repo(namespace.db_path, clock, namespace.tmp_path)
    app = _build_app(repository=repo, clock=clock, project_dir=namespace.tmp_path)
    client = TestClient(app, headers={"Host": "127.0.0.1", "Authorization": f"Bearer {TOKEN}"})
    namespace.repo = repo
    namespace.clock = clock
    namespace.client = client
    return namespace


def _report(namespace, month: str, *, include_active: bool = True):
    """Полный результат тем же генератором, что использует GUI."""
    return ReportService(
        namespace.repo,
        namespace.clock,
        reports_path=namespace.tmp_path / "reports",
    ).generate(month, include_active=include_active)


def _calc(namespace, month: str, *, include_active: bool = True):
    """Расчётная модель месяца тем же генератором, что использует GUI."""
    return _report(namespace, month, include_active=include_active).calculation


def _day(calc, iso_date: str):
    target = _dt(iso_date + "T00:00:00+03:00").date()
    for day in calc.days:
        if day.date == target:
            return day
    raise AssertionError(f"день {iso_date} отсутствует в расчёте")


def _get(client, path: str, **kwargs):
    return client.get(BASE + path, **kwargs)


def _post(client, path: str, json=None, **kwargs):
    return client.post(BASE + path, json=json, **kwargs)


def _create_interval(client, start: str, end: str, **kwargs):
    response = _post(client, "/intervals", {"start_at": start, "end_at": end}, **kwargs)
    assert response.status_code in (200, 201), response.text
    return response.json()


# ---------------------------------------------------------------------- AC-01

class TestAC01StartStopRestart:
    def test_start_stop_start_creates_two_intervals_one_active(self, env):
        client = env.client
        started = _post(client, "/tracking/start", {"start_at": "2026-12-31T09:00:00+03:00"})
        assert started.status_code in (200, 201), started.text
        state = _get(client, "/tracking/state").json()
        assert state["active"] is True
        assert state["active_interval"]["start_at"] == "2026-12-31T09:00:00+03:00"

        stopped = _post(client, "/tracking/stop", {"end_at": "2026-12-31T10:30:00+03:00"})
        assert stopped.status_code in (200, 201), stopped.text
        first = stopped.json()["interval"] if "interval" in stopped.json() else stopped.json()
        assert first["duration_seconds"] == 5400
        assert first["active"] is False

        restarted = _post(client, "/tracking/start", {"start_at": "2026-12-31T11:00:00+03:00"})
        assert restarted.status_code in (200, 201), restarted.text

        listing = _get(client, "/intervals", params={"limit": 10}).json()
        assert listing["total"] == 2
        state = _get(client, "/tracking/state").json()
        assert state["active"] is True
        assert state["active_interval"]["start_at"] == "2026-12-31T11:00:00+03:00"

    def test_second_start_conflicts_and_stop_without_active_conflicts(self, env):
        client = env.client
        first_start = _post(client, "/tracking/start", {"start_at": "2026-12-31T09:00:00+03:00"})
        assert first_start.status_code == 201
        duplicate_start = _post(client, "/tracking/start", {"start_at": "2026-12-31T09:00:00+03:00"})
        assert duplicate_start.status_code == 409
        assert duplicate_start.json()["error"]["code"] == "ACTIVE_INTERVAL_EXISTS"

        _post(client, "/tracking/stop", {"end_at": "2026-12-31T10:00:00+03:00"})
        empty_stop = _post(client, "/tracking/stop", {"end_at": "2026-12-31T11:00:00+03:00"})
        assert empty_stop.status_code == 409
        assert empty_stop.json()["error"]["code"] == "NO_ACTIVE_INTERVAL"


# ---------------------------------------------------------------------- AC-02

class TestAC02LunchNoSubtraction:
    def test_monday_with_hour_break_exactly_8h(self, env):
        client = env.client
        _create_interval(client, "2026-12-07T09:00:00+03:00", "2026-12-07T12:00:00+03:00")
        _create_interval(client, "2026-12-07T13:00:00+03:00", "2026-12-07T18:00:00+03:00")
        calc = _calc(env, "2026-12")
        day = _day(calc, "2026-12-07")
        assert day.worked_seconds == 8 * 3600
        assert day.norm_seconds == 8 * 3600
        assert day.overtime_seconds == 0
        assert day.shortfall_seconds == 0

    def test_continuous_nine_hour_day_counts_full_time_no_auto_lunch(self, env):
        client = env.client
        _create_interval(client, "2026-12-07T09:00:00+03:00", "2026-12-07T18:00:00+03:00")
        calc = _calc(env, "2026-12")
        day = _day(calc, "2026-12-07")
        assert day.worked_seconds == 9 * 3600
        assert day.overtime_seconds == 3600


# ---------------------------------------------------------------------- AC-03

class TestAC03FridayNorm:
    def test_friday_rule_is_405_minutes(self, env):
        response = _get(env.client, "/calendar/days/2026-12-04")
        assert response.status_code == 200
        body = response.json()
        assert body["kind"] == "WORKDAY"
        assert body["norm_minutes"] == 405
        assert body["source"] == "TEMPLATE"

    def test_saturday_sunday_template_are_day_off(self, env):
        for iso in ("2026-12-05", "2026-12-06"):
            body = _get(env.client, f"/calendar/days/{iso}").json()
            assert body["kind"] == "DAY_OFF"
            assert body["norm_minutes"] == 0


# ---------------------------------------------------------------------- AC-04

class TestAC04WeekendWorkIsOvertime:
    def test_sunday_work_fully_counts_as_overtime(self, env):
        client = env.client
        _create_interval(client, "2026-12-06T10:00:00+03:00", "2026-12-06T12:00:00+03:00")
        calc = _calc(env, "2026-12")
        day = _day(calc, "2026-12-06")
        assert day.norm_seconds == 0
        assert day.worked_seconds == 7200
        assert day.overtime_seconds == 7200
        assert day.shortfall_seconds == 0


# ---------------------------------------------------------------------- AC-05

class TestAC05CalendarOverrides:
    def test_weekday_off_and_weekend_workday_with_comments(self, env):
        client = env.client
        put_off = client.put(
            BASE + "/calendar/days/2026-12-07",
            json={"kind": "DAY_OFF", "norm_minutes": 0, "comment": "Перенесённый выходной"},
        )
        assert put_off.status_code in (200, 201), put_off.text
        put_work = client.put(
            BASE + "/calendar/days/2026-12-12",
            json={"kind": "WORKDAY", "norm_minutes": 480, "comment": "Рабочая суббота"},
        )
        assert put_work.status_code in (200, 201), put_work.text

        month = _get(client, "/calendar/days", params={"month": "2026-12"}).json()
        by_date = {day["date"]: day for day in month["days"]}
        assert by_date["2026-12-07"]["kind"] == "DAY_OFF"
        assert by_date["2026-12-07"]["source"] == "OVERRIDE"
        assert by_date["2026-12-07"]["weekday"] == 0
        assert by_date["2026-12-12"]["kind"] == "WORKDAY"
        assert by_date["2026-12-12"]["norm_minutes"] == 480
        assert by_date["2026-12-12"]["weekday"] == 5

        _create_interval(client, "2026-12-12T09:00:00+03:00", "2026-12-12T18:00:00+03:00")
        calc = _calc(env, "2026-12")
        saturday = _day(calc, "2026-12-12")
        assert saturday.norm_seconds == 480 * 60
        assert saturday.overtime_seconds == 3600
        monday = _day(calc, "2026-12-07")
        assert monday.norm_seconds == 0

    def test_override_validation_and_reset_to_template(self, env):
        client = env.client
        bad_off = client.put(
            BASE + "/calendar/days/2026-12-07",
            json={"kind": "DAY_OFF", "norm_minutes": 300},
        )
        assert bad_off.status_code == 422
        bad_work = client.put(
            BASE + "/calendar/days/2026-12-07",
            json={"kind": "WORKDAY", "norm_minutes": 1441},
        )
        assert bad_work.status_code == 422

        put = client.put(BASE + "/calendar/days/2026-12-07", json={"kind": "DAY_OFF"})
        assert put.status_code in (200, 201)
        reset = client.delete(BASE + "/calendar/days/2026-12-07")
        assert reset.status_code in (200, 204)
        body = _get(client, "/calendar/days/2026-12-07").json()
        assert body["source"] == "TEMPLATE"
        assert body["kind"] == "WORKDAY"
        assert body["norm_minutes"] == 480


# ---------------------------------------------------------------------- AC-06

class TestAC06MidnightSplit:
    def test_interval_across_midnight_split_between_moscow_dates(self, env):
        client = env.client
        created = _create_interval(client, "2026-12-09T23:00:00+03:00", "2026-12-10T02:00:00+03:00")
        assert created["duration_seconds"] == 3 * 3600

        calc = _calc(env, "2026-12")
        assert _day(calc, "2026-12-09").worked_seconds == 3600
        assert _day(calc, "2026-12-10").worked_seconds == 7200

        listing = _get(client, "/intervals", params={"month": "2026-12"}).json()
        assert listing["total"] == 1
        assert listing["items"][0]["id"] == created["id"]


# ---------------------------------------------------------------------- AC-07

class TestAC07MonthBoundary:
    def test_interval_across_month_boundary_splits_per_month(self, env):
        client = env.client
        created = _create_interval(client, "2026-11-30T23:00:00+03:00", "2026-12-01T02:00:00+03:00")

        november = _get(client, "/intervals", params={"month": "2026-11"}).json()
        assert [item["id"] for item in november["items"]] == [created["id"]]
        december = _get(client, "/intervals", params={"month": "2026-12"}).json()
        assert [item["id"] for item in december["items"]] == [created["id"]]
        october = _get(client, "/intervals", params={"month": "2026-10"}).json()
        assert october["total"] == 0

        dec_calc = _calc(env, "2026-12")
        assert _day(dec_calc, "2026-12-01").worked_seconds == 7200
        assert all(day.date.isoformat() != "2026-11-30" for day in dec_calc.days)
        nov_calc = _calc(env, "2026-11")
        assert _day(nov_calc, "2026-11-30").worked_seconds == 3600
        assert dec_calc.interval_count == 1


# ---------------------------------------------------------------- AC-08/09/10

class TestAC08_10PersistenceAndMixedStartStop:
    def test_active_interval_survives_repository_reopen(self, env):
        started = _post(env.client, "/tracking/start", {"start_at": "2026-12-31T09:00:00+03:00"})
        assert started.status_code in (200, 201)
        env.client.close()

        _reopen(env, FrozenClock(_dt("2026-12-31T12:00:00+03:00")))
        state = _get(env.client, "/tracking/state").json()
        assert state["active"] is True
        assert state["active_interval"]["start_at"] == "2026-12-31T09:00:00+03:00"
        assert state["today"]["worked_seconds"] == 3 * 3600

        stopped = _post(env.client, "/tracking/stop", {"end_at": "2026-12-31T12:00:00+03:00"})
        assert stopped.status_code in (200, 201)
        listing = _get(env.client, "/intervals").json()
        assert listing["total"] == 1
        assert listing["items"][0]["duration_seconds"] == 3 * 3600
        assert listing["items"][0]["active"] is False


# ---------------------------------------------------------------------- AC-11

class TestAC11Idempotency:
    def test_same_key_same_body_replays_response_without_duplicate(self, env):
        headers = {"Idempotency-Key": "start-key-1"}
        body = {"start_at": "2026-12-31T09:00:00+03:00"}
        first = _post(env.client, "/tracking/start", body, headers=headers)
        assert first.status_code in (200, 201)
        second = _post(env.client, "/tracking/start", body, headers=headers)
        assert second.status_code == first.status_code
        assert second.json() == first.json()
        listing = _get(env.client, "/intervals", params={"active": "true"}).json()
        assert listing["total"] == 1

    def test_same_key_other_body_is_rejected(self, env):
        headers = {"Idempotency-Key": "start-key-2"}
        first = _post(env.client, "/tracking/start", {"start_at": "2026-12-31T09:00:00+03:00"}, headers=headers)
        assert first.status_code in (200, 201)
        _post(env.client, "/tracking/stop", {"end_at": "2026-12-31T10:00:00+03:00"})
        conflict = _post(env.client, "/tracking/start", {"start_at": "2026-12-31T11:00:00+03:00"}, headers=headers)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


# ---------------------------------------------------------------------- AC-12

class TestAC12DeleteRestore:
    def test_delete_excludes_from_report_and_restore_reincludes_with_conflict_checks(self, env):
        client = env.client
        keep = _create_interval(client, "2026-12-31T06:00:00+03:00", "2026-12-31T09:00:00+03:00")
        victim = _create_interval(client, "2026-12-31T09:00:00+03:00", "2026-12-31T10:00:00+03:00")

        stale_patch = client.patch(
            BASE + f"/intervals/{victim['id']}",
            json={"version": 99, "end_at": "2026-12-31T11:00:00+03:00"},
        )
        assert stale_patch.status_code == 409
        assert stale_patch.json()["error"]["code"] == "VERSION_CONFLICT"

        removed = client.delete(BASE + f"/intervals/{victim['id']}")
        assert removed.status_code in (200, 204)
        calc_after_delete = _calc(env, "2026-12")
        day = _day(calc_after_delete, "2026-12-31")
        assert day.worked_seconds == 3 * 3600
        assert victim["id"] not in day.interval_ids

        blocker = _create_interval(client, "2026-12-31T09:30:00+03:00", "2026-12-31T10:30:00+03:00")
        blocked_restore = client.post(BASE + f"/intervals/{victim['id']}/restore")
        assert blocked_restore.status_code == 409
        assert blocked_restore.json()["error"]["code"] == "INTERVAL_OVERLAP"
        client.delete(BASE + f"/intervals/{blocker['id']}")
        restored = client.post(BASE + f"/intervals/{victim['id']}/restore")
        assert restored.status_code in (200, 201)
        assert restored.json()["version"] == victim["version"] + 2

        calc_final = _calc(env, "2026-12")
        day = _day(calc_final, "2026-12-31")
        assert victim["id"] in day.interval_ids

    def test_deleted_records_hidden_by_default_and_restorable_once(self, env):
        client = env.client
        created = _create_interval(client, "2026-12-31T09:00:00+03:00", "2026-12-31T10:00:00+03:00")
        client.delete(BASE + f"/intervals/{created['id']}")
        default_list = _get(client, "/intervals").json()
        assert default_list["total"] == 0
        with_deleted = _get(client, "/intervals", params={"include_deleted": "true"}).json()
        assert with_deleted["total"] == 1
        assert with_deleted["items"][0]["deleted_at"] is not None
        second_delete = client.delete(BASE + f"/intervals/{created['id']}")
        assert second_delete.status_code == 404


# ---------------------------------------------------------------------- AC-13

class TestAC13ActiveIntervalInReport:
    def test_report_includes_active_until_cutoff_and_leaves_it_active(self, env):
        _reopen(env, FrozenClock(_dt("2026-12-03T12:00:00+03:00")))
        client = env.client
        started = _post(client, "/tracking/start", {"start_at": "2026-12-03T09:00:00+03:00"})
        assert started.status_code in (200, 201), started.text

        report = _post(client, "/reports/monthly", {"month": "2026-12", "include_active": True}).json()
        assert report["interim"] is True
        assert "незаверш" in report["markdown"].lower()
        calc = _calc(env, "2026-12")
        day = _day(calc, "2026-12-03")
        assert day.worked_seconds == 3 * 3600
        active = _get(client, "/intervals", params={"active": "true"}).json()
        assert active["total"] == 1
        assert active["items"][0]["end_at"] is None

        excluded = _post(
            client, "/reports/monthly", {"month": "2026-12", "include_active": False}
        ).json()
        calc_excl = _calc(env, "2026-12", include_active=False)
        assert _day(calc_excl, "2026-12-03").worked_seconds == 0
        assert calc_excl.excluded_active_interval_ids, "активный интервал должен быть указан отдельно"


# ---------------------------------------------------------------------- AC-14

class TestAC14CurrentMonthCutoff:
    @pytest.mark.parametrize(
        ("now_text", "expected_norm_seconds"),
        [
            ("2026-12-15T23:59:59+03:00", (3 * 480 + 2 * 405 + 6 * 480) * 60),
            ("2026-12-16T00:00:00+03:00", (3 * 480 + 2 * 405 + 6 * 480 + 480) * 60),
        ],
    )
    def test_norm_counts_through_current_date_only_future_no_shortfall(self, env, now_text, expected_norm_seconds):
        _reopen(env, FrozenClock(_dt(now_text)))
        report = _post(env.client, "/reports/monthly", {"month": "2026-12"}).json()
        calc = _calc(env, "2026-12")
        assert calc.norm_seconds == expected_norm_seconds
        assert calc.shortfall_seconds == expected_norm_seconds, (
            "при нулевой отработке недоработка равна норме только уже наступивших дат, "
            "будущие даты её не увеличивают"
        )
        assert calc.worked_seconds == 0
        assert calc.interim is True
        assert report["interim"] is True

    def test_future_month_report_rejected(self, env):
        response = _post(env.client, "/reports/monthly", {"month": "2027-01"})
        assert response.status_code == 409 or response.status_code == 400
        assert response.json()["error"]["code"] == "REPORT_PERIOD_IN_FUTURE"


# ---------------------------------------------------------------------- AC-15

class TestAC15ServiceApiSameModel:
    def test_service_and_api_produce_identical_markdown_and_cutoff(self, env):
        _reopen(env, FrozenClock(_dt("2026-12-03T12:00:00+03:00")))
        client = env.client
        _create_interval(client, "2026-12-03T09:00:00+03:00", "2026-12-03T11:00:00+03:00")
        _post(client, "/tracking/start", {"start_at": "2026-12-03T11:30:00+03:00"})

        api_report = _post(client, "/reports/monthly", {"month": "2026-12"}).json()
        service = _report(env, "2026-12")
        assert api_report["markdown"] == service.markdown
        assert _moscow(api_report["generated_at"]) == service.generated_at.isoformat()
        assert api_report["month"] == service.month == "2026-12"
        assert api_report["interim"] == service.interim


# ---------------------------------------------------------------------- AC-16

class TestAC16AuthAndCors:
    def test_requests_without_or_with_wrong_token_are_unauthorized(self, env):
        client = env.client
        no_token = client.get(BASE + "/tracking/state", headers={"Authorization": ""})
        assert no_token.status_code == 401
        assert no_token.json()["error"]["code"] in ("UNAUTHORIZED", "INVALID_TOKEN")
        wrong = client.get(
            BASE + "/tracking/state", headers={"Authorization": "Bearer wrong-token"}
        )
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "INVALID_TOKEN"

        write = client.post(BASE + "/tracking/start", json={}, headers={"Authorization": ""})
        assert write.status_code == 401
        assert _get(client, "/intervals").json()["total"] == 0, "мутации без токена не должны выполняться"

    def test_cross_origin_requests_get_no_cors_headers(self, env):
        client = env.client
        preflight = client.options(
            BASE + "/tracking/state",
            headers={
                "Origin": "http://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight.headers.get("access-control-allow-origin") is None
        simple = client.get(
            BASE + "/intervals", headers={"Origin": "http://evil.example"}
        )
        assert simple.headers.get("access-control-allow-origin") is None


# ---------------------------------------------------------------------- AC-17

class TestAC17TimezoneIndependence:
    def test_labels_are_moscow_and_independent_of_windows_zone(self, env, monkeypatch):
        monkeypatch.setenv("TZ", "America/New_York")
        client = env.client
        created = _create_interval(client, "2026-12-03T09:00:00+03:00", "2026-12-03T12:00:00+03:00")
        assert _moscow(created["start_at"]) == "2026-12-03T09:00:00+03:00"
        assert _moscow(created["end_at"]) == "2026-12-03T12:00:00+03:00"
        report = _post(client, "/reports/monthly", {"month": "2026-12"}).json()
        assert _moscow(report["generated_at"]) == env.clock.now().isoformat()
        calc = _calc(env, "2026-12")
        assert _day(calc, "2026-12-03").worked_seconds == 3 * 3600


# ---------------------------------------------------------------------- AC-18

class TestAC18Backups:
    def test_one_backup_per_moscow_day_and_rotation_keeps_last_seven(self, tmp_path):
        db_path = tmp_path / "data" / "time-tracker.db"
        initial_clock = FrozenClock(_dt("2026-12-03T10:00:00+03:00"))
        SQLiteRepository(db_path, now=initial_clock.now).initialize()
        manager = BackupManager(db_path, tmp_path / "data" / "backups", now=initial_clock.now)

        first = manager.daily_backup()
        assert first is not None and first.exists()
        assert manager.daily_backup() is None, "вторая копия в те же московские сутки не создаётся"

        for day in range(4, 12):
            manager._now = FrozenClock(_dt(f"2026-12-{day:02d}T09:00:00+03:00")).now
            manager.daily_backup()

        backups = manager.list_backups()
        assert len(backups) == 7, "хранятся только последние 7 ежедневных копий"
        dates = sorted(name.name for name in backups)
        assert dates[0].startswith("time-tracker-20261205-")
        assert dates[-1].startswith("time-tracker-20261211-")
        assert not (tmp_path / "data" / "backups" / f"time-tracker-20261204-090000.db").exists()

    def test_backup_content_is_consistent_sqlite_snapshot(self, tmp_path):
        db_path = tmp_path / "data" / "time-tracker.db"
        clock = FrozenClock(_dt("2026-12-31T12:00:00+03:00"))
        repo = _make_repo(db_path, clock, tmp_path)
        try:
            repo.create_interval(
                _dt("2026-12-03T09:00:00+03:00"),
                _dt("2026-12-03T12:00:00+03:00"),
                clock.now(),
            )
            manager = BackupManager(db_path, tmp_path / "data" / "backups", now=clock.now)
            backup = manager.create_backup()
            import sqlite3

            conn = sqlite3.connect(backup)
            try:
                count = conn.execute("SELECT COUNT(*) FROM work_intervals").fetchone()[0]
            finally:
                conn.close()
            assert count == 1
        finally:
            repo.close()


# --------------------------------------------------- точность секунд и 422

class TestValidationExactSecondsAndOffsets:
    def test_naive_z_and_other_offsets_are_422(self, env):
        client = env.client
        for bad_start, bad_end in [
            ("2026-12-31T09:00:00", "2026-12-31T12:00:00"),
            ("2026-12-31T09:00:00Z", "2026-12-31T12:00:00Z"),
            ("2026-12-31T09:00:00+05:00", "2026-12-31T12:00:00+03:00"),
        ]:
            response = _post(client, "/intervals", {"start_at": bad_start, "end_at": bad_end})
            assert response.status_code == 422, (bad_start, response.status_code)

    def test_end_not_after_start_is_422(self, env):
        response = _post(
            env.client,
            "/intervals",
            {"start_at": "2026-12-31T12:00:00+03:00", "end_at": "2026-12-31T12:00:00+03:00"},
        )
        assert response.status_code == 422

    def test_future_labels_are_422(self, env):
        response = _post(
            env.client,
            "/intervals",
            {"start_at": "2027-01-05T10:00:00+03:00", "end_at": "2027-01-05T11:00:00+03:00"},
        )
        assert response.status_code == 422

    def test_overlapping_creation_is_409_with_conflict_ids(self, env):
        client = env.client
        first = _create_interval(client, "2026-12-31T08:00:00+03:00", "2026-12-31T09:00:00+03:00")
        overlap = _post(
            client,
            "/intervals",
            {"start_at": "2026-12-31T08:30:00+03:00", "end_at": "2026-12-31T10:00:00+03:00"},
        )
        assert overlap.status_code == 409
        body = overlap.json()
        assert body["error"]["code"] == "INTERVAL_OVERLAP"
        assert first["id"] in body["error"]["details"].get("conflicting_interval_ids", [])

    def test_durations_are_exact_seconds_with_moscow_offset(self, env):
        created = _create_interval(
            env.client, "2026-12-31T09:00:01+03:00", "2026-12-31T10:30:31+03:00"
        )
        assert created["duration_seconds"] == 5430
        assert _moscow(created["start_at"]) == "2026-12-31T09:00:01+03:00"
