from __future__ import annotations

import logging

import pytest

from time_tracker.logging_config import ExpectedDisconnectFilter, setup_logging


def reset_record(*, name="asyncio", func="_call_connection_lost", error=None):
    if error is None:
        error = ConnectionResetError(10054, "peer closed")
        error.winerror = 10054
    return logging.LogRecord(
        name,
        logging.ERROR,
        "asyncio/proactor_events.py",
        165,
        "Exception in callback",
        (),
        (type(error), error, error.__traceback__),
        func,
    )


def test_expected_disconnect_filter_registered_on_handler(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TIME_TRACKER_HOME", str(tmp_path))
    root = logging.getLogger()
    previous_handlers = list(root.handlers)
    handler = setup_logging()
    try:
        assert any(isinstance(item, ExpectedDisconnectFilter) for item in handler.filters)
        processor = getattr(handler, "filter")
        assert processor(reset_record()) is False
        assert isinstance(processor(reset_record(func="_call_soon")), logging.LogRecord)
        assert isinstance(processor(reset_record(error=RuntimeError("other"))), logging.LogRecord)
    finally:
        root.handlers = previous_handlers
        handler.close()


@pytest.mark.parametrize(
    "name,func,winerror,expected",
    [
        ("asyncio", "_call_connection_lost", 10061, True),
        ("uvicorn.error", "_call_connection_lost", 10054, True),
        ("asyncio", "_call_soon", 10054, True),
        ("asyncio", "_call_connection_lost", None, True),
    ],
)
def test_other_network_and_callback_errors_are_kept(name, func, winerror, expected) -> None:
    error = ConnectionResetError(10054, "different")
    error.winerror = winerror
    record = reset_record(name=name, func=func, error=error)
    assert ExpectedDisconnectFilter().filter(record) is expected
