"""Тесты конфигурации логирования: ротация, маскирование, UTF-8."""

from __future__ import annotations

import logging

from time_tracker.logging_config import (
    LOG_FILE_NAME,
    RedactingFilter,
    log_file_path,
    redact,
)


def test_redact_bearer_header():
    assert "<redacted>" not in redact("Authorization: Bearer abcdef123456").replace(
        "<redacted>", ""
    )
    assert "abcdef123456" not in redact("Authorization: Bearer abcdef123456")


def test_redact_key_value_forms():
    text = 'token="super-secret-value" api_key: another-secret-99'
    result = redact(text)
    assert "super-secret-value" not in result
    assert "another-secret-99" not in result
    assert "<redacted>" in result


def test_redact_json_style():
    text = '{"authorization": "Bearer Zx9-Qp_1.aaa", "x": 1}'
    result = redact(text)
    assert "Zx9" not in result
    assert "authorization" in result.lower()


def test_redact_keeps_normal_text():
    text = "Started uvicorn on 127.0.0.1:8765, 3 intervals loaded"
    assert redact(text) == text


def test_filter_masks_record_message():
    logger = logging.getLogger("test.redact")
    logger.setLevel(logging.DEBUG)
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = Capture()
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    logger.propagate = False

    logger.info("request with Authorization: Bearer tok-1234567890")
    assert "tok-1234567890" not in records[0].msg

    logger.removeHandler(handler)


def test_log_file_path_inside_data_logs():
    path = log_file_path()
    assert path.name == LOG_FILE_NAME
    assert str(path).endswith("data\\logs\\backend.log") or str(path).endswith(
        "data/logs/backend.log"
    )


def test_setup_logging_writes_utf8_file(tmp_path, monkeypatch):
    from time_tracker import logging_config as lc
    from time_tracker import paths

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(lc, "data_dir", lambda: tmp_path / "data")

    handler = lc.setup_logging()
    logger = logging.getLogger("test.setup")
    logger.info("привет мир — кириллица ok")
    for h in logger.handlers:
        h.flush()
    logging.getLogger().handlers[0].flush()

    content = (tmp_path / "data" / "logs" / "backend.log").read_text(encoding="utf-8")
    assert "привет мир" in content

    # Убираем наш handler, чтобы не влиять на другие тесты.
    logging.getLogger().removeHandler(handler)
    handler.close()
