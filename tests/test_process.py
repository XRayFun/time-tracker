"""Тесты одноэкземплярной блокировки backend."""

from __future__ import annotations

import os
import sys

import pytest

from time_tracker.api.process import (
    MUTEX_NAME,
    SingleInstanceError,
    SingleInstanceLock,
    is_already_running,
)


@pytest.fixture(autouse=True)
def isolate_process_lock(monkeypatch, request):
    # Unit tests never contend with a real running backend's production mutex.
    name = f"Local\\time-tracker-test-{os.getpid()}-{request.node.name}"
    monkeypatch.setattr("time_tracker.api.process.MUTEX_NAME", name)


def test_acquire_and_release(tmp_path):
    with SingleInstanceLock():
        # Вторая блокировка в том же процессе должна быть отклонена.
        with pytest.raises(SingleInstanceError):
            SingleInstanceLock().acquire()
    # После release повторный acquire возможен.
    with SingleInstanceLock():
        pass


def test_second_instance_rejected():
    first = SingleInstanceLock()
    first.acquire()
    try:
        with pytest.raises(SingleInstanceError):
            SingleInstanceLock().acquire()
    finally:
        first.release()


def test_context_manager_releases_on_exception():
    with pytest.raises(ValueError):
        with SingleInstanceLock():
            raise ValueError("boom")
    # Блокировка освобождена — можно взять снова.
    with SingleInstanceLock():
        pass


def test_is_already_running_false_when_free():
    assert is_already_running() is False


def test_is_already_running_true_when_locked():
    with SingleInstanceLock():
        assert is_already_running() is True


def test_mutex_name_local_session():
    # Local\ — мьютекс не виден другим сессиям (не глобальный).
    assert MUTEX_NAME.startswith("Local\\")
