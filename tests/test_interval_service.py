"""Тесты IntervalService: журнал, редактирование, мягкое удаление, восстановление."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from test_tracking_service import FakeRepository, MutableClock, msk

from time_tracker.application.intervals import IntervalService
from time_tracker.domain.errors import ConflictError, NotFoundError, ValidationError


def make_service(now: datetime | None = None) -> tuple[IntervalService, FakeRepository, MutableClock]:
    # Базовое «сейчас» — следующий день, чтобы все метки 07.12 были в прошлом.
    clock = MutableClock(now or msk(2026, 12, 8, 12, 0, 0))
    repo = FakeRepository()
    return IntervalService(repo, clock), repo, clock


# ------------------------------------------------------------------ create ---


def test_create_closed_interval() -> None:
    service, _repo, _clock = make_service()
    interval = service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    assert interval.id is not None
    assert interval.end_at == msk(2026, 12, 7, 12, 0, 0)
    assert interval.active is False
    fetched = service.get(interval.id)
    assert fetched.start_at == msk(2026, 12, 7, 9, 0, 0)


def test_comment_normalization_and_update_semantics() -> None:
    service, _repo, _clock = make_service()
    interval = service.create(
        msk(2026, 12, 7, 9, 0, 0),
        msk(2026, 12, 7, 12, 0, 0),
        comment="  Работа над задачей  ",
    )
    assert interval.comment == "Работа над задачей"
    preserved = service.update(
        interval.id,
        end_at=msk(2026, 12, 7, 12, 30, 0),
        version=interval.version,
    )
    assert preserved.comment == "Работа над задачей"
    renamed = service.update(
        interval.id, comment=" Новый комментарий ", version=preserved.version
    )
    assert renamed.comment == "Новый комментарий"
    cleared = service.update(interval.id, comment=None, version=renamed.version)
    assert cleared.comment is None
    blank = service.create(
        msk(2026, 12, 7, 13, 0, 0),
        msk(2026, 12, 7, 14, 0, 0),
        comment="   ",
    )
    assert blank.comment is None


def test_comment_length_limit() -> None:
    service, _repo, _clock = make_service()
    with pytest.raises(ValidationError) as exc:
        service.create(
            msk(2026, 12, 7, 9, 0, 0),
            msk(2026, 12, 7, 12, 0, 0),
            comment="x" * 501,
        )
    assert exc.value.code == "INVALID_INTERVAL_COMMENT"


def test_create_end_not_after_start_rejected() -> None:
    service, _repo, _clock = make_service()
    with pytest.raises(ValidationError) as exc:
        service.create(msk(2026, 12, 7, 12, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    assert exc.value.code == "END_NOT_AFTER_START"
    with pytest.raises(ValidationError):
        service.create(msk(2026, 12, 7, 13, 0, 0), msk(2026, 12, 7, 12, 0, 0))


def test_create_future_rejected() -> None:
    service, _repo, clock = make_service()
    future = clock.now() + timedelta(seconds=1)
    with pytest.raises(ValidationError) as exc:
        service.create(future, future + timedelta(hours=1))
    assert exc.value.code == "FUTURE_TIME"


def test_create_overlap_rejected_with_ids() -> None:
    service, _repo, _clock = make_service()
    first = service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    second = service.create(msk(2026, 12, 7, 13, 0, 0), msk(2026, 12, 7, 18, 0, 0))
    with pytest.raises(ConflictError) as exc:
        service.create(msk(2026, 12, 7, 11, 0, 0), msk(2026, 12, 7, 14, 0, 0))
    assert exc.value.code == "INTERVAL_OVERLAP"
    assert set(exc.value.details["conflicting_interval_ids"]) == {first.id, second.id}
    # Касание границами [9-12) и [12-14) допустимо.
    touching = service.create(msk(2026, 12, 7, 12, 0, 0), msk(2026, 12, 7, 12, 30, 0))
    assert touching.id > 0


def test_create_with_naive_or_wrong_offset_rejected() -> None:
    service, _repo, _clock = make_service()
    with pytest.raises(ValidationError):
        service.create(datetime(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 10, 0, 0))
    with pytest.raises(ValidationError):
        service.create(msk(2026, 12, 7, 9, 0, 0), datetime(2026, 12, 7, 10, 0, 0, tzinfo=None))


# -------------------------------------------------------------------- list ---


def test_list_month_includes_boundary_crossing_interval() -> None:
    service, _repo, _clock = make_service()
    # Интервал через границу ноября и декабря.
    service.create(msk(2026, 11, 30, 23, 0, 0), msk(2026, 12, 1, 2, 0, 0))
    service.create(msk(2026, 12, 3, 9, 0, 0), msk(2026, 12, 3, 12, 0, 0))

    december = service.list(month="2026-12")
    assert december["total"] == 2
    november = service.list(month="2026-11")
    assert november["total"] == 1
    assert november["items"][0].start_at == msk(2026, 11, 30, 23, 0, 0)


def test_list_pagination_and_sorting() -> None:
    service, _repo, _clock = make_service()
    service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 10, 0, 0))
    service.create(msk(2026, 12, 7, 11, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    service.create(msk(2026, 12, 7, 13, 0, 0), msk(2026, 12, 7, 14, 0, 0))

    page = service.list(limit=2, offset=0)
    assert page["total"] == 3
    assert page["limit"] == 2
    # От новых к старым.
    assert [i.start_at for i in page["items"]] == [
        msk(2026, 12, 7, 13, 0, 0),
        msk(2026, 12, 7, 11, 0, 0),
    ]
    second = service.list(limit=2, offset=2)
    assert len(second["items"]) == 1


def test_list_active_filter() -> None:
    service, repo, clock = make_service()
    service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 10, 0, 0))
    from time_tracker.application.tracking import TrackingService

    TrackingService(repo, clock).start()
    items = service.list(active=True)["items"]
    assert len(items) == 1 and items[0].active is True
    assert service.list(active=False)["total"] == 1


def test_list_validation_errors() -> None:
    service, _repo, _clock = make_service()
    with pytest.raises(ValidationError):
        service.list(month="2026-13")
    with pytest.raises(ValidationError):
        service.list(month="декабрь")
    with pytest.raises(ValidationError):
        service.list(from_date="2026-12-04")
    with pytest.raises(ValidationError):
        service.list(from_date="2026-12-04", to_date="2026-12-01")
    with pytest.raises(ValidationError):
        service.list(month="2026-12", from_date="2026-12-04", to_date="2026-12-05")
    with pytest.raises(ValidationError):
        service.list(limit=0)
    with pytest.raises(ValidationError):
        service.list(limit=501)


def test_get_missing_not_found() -> None:
    service, _repo, _clock = make_service()
    with pytest.raises(NotFoundError):
        service.get(999)


# ------------------------------------------------------------------ update ---


def test_update_start_only_preserves_end() -> None:
    service, _repo, _clock = make_service()
    interval = service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    updated = service.update(
        interval.id,
        start_at=msk(2026, 12, 7, 10, 0, 0),
        end_at=None,
        version=interval.version,
    )
    assert updated.start_at == msk(2026, 12, 7, 10, 0, 0)
    assert updated.end_at == msk(2026, 12, 7, 12, 0, 0)
    assert updated.version == interval.version + 1


def test_update_end_only_and_active_record_edit() -> None:
    service, repo, clock = make_service()
    from time_tracker.application.tracking import TrackingService

    active = TrackingService(repo, clock).start(msk(2026, 12, 7, 9, 0, 0))
    # Явное редактирование активной записи: только start_at, end не «очищается».
    updated = service.update(
        active.id,
        start_at=msk(2026, 12, 7, 9, 30, 0),
        end_at=None,
        version=active.version,
    )
    assert updated.end_at is None
    assert updated.active is True
    # Закрытие активной записи через редактирование end_at.
    clock.value = msk(2026, 12, 7, 18, 0, 0)
    closed = service.update(updated.id, end_at=msk(2026, 12, 7, 18, 0, 0), version=updated.version)
    assert closed.end_at == msk(2026, 12, 7, 18, 0, 0)
    assert closed.active is False


def test_update_version_conflict() -> None:
    service, _repo, _clock = make_service()
    interval = service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    with pytest.raises(ConflictError) as exc:
        service.update(
            interval.id,
            start_at=msk(2026, 12, 7, 10, 0, 0),
            version=interval.version + 5,
        )
    assert exc.value.code == "VERSION_CONFLICT"


def test_update_overlap_rejected_excluding_self() -> None:
    service, _repo, _clock = make_service()
    first = service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    second = service.create(msk(2026, 12, 7, 13, 0, 0), msk(2026, 12, 7, 18, 0, 0))
    with pytest.raises(ConflictError) as exc:
        service.update(second.id, start_at=msk(2026, 12, 7, 11, 0, 0), version=second.version)
    assert exc.value.code == "INTERVAL_OVERLAP"
    assert first.id in exc.value.details["conflicting_interval_ids"]
    # Перенос собственной записи поверх самой себя допустим.
    moved = service.update(second.id, start_at=msk(2026, 12, 7, 12, 30, 0), version=second.version)
    assert moved.start_at == msk(2026, 12, 7, 12, 30, 0)


def test_update_future_rejected() -> None:
    service, _repo, clock = make_service()
    interval = service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0))
    with pytest.raises(ValidationError) as exc:
        service.update(
            interval.id,
            end_at=clock.now() + timedelta(seconds=1),
            version=interval.version,
        )
    assert exc.value.code == "FUTURE_TIME"


# ------------------------------------------------------------ delete/restore ---


def test_delete_and_restore_cycle() -> None:
    service, _repo, clock = make_service()
    interval = service.create(msk(2026, 12, 7, 9, 0, 0), msk(2026, 12, 7, 12, 0, 0))

    deleted = service.delete(interval.id)
    assert deleted.deleted_at == clock.now()
    assert service.list()["total"] == 0
    assert service.list(include_deleted=True)["total"] == 1
    assert service.get(interval.id).deleted_at is not None

    clock.value = msk(2026, 12, 7, 15, 0, 0)
    restored = service.restore(interval.id)
    assert restored.deleted_at is None
    assert restored.version == deleted.version + 1
    assert service.list()["total"] == 1


def test_delete_missing_not_found() -> None:
    service, _repo, _clock = make_service()
    with pytest.raises(NotFoundError):
        service.delete(999)
