"""Запуск backend: uvicorn только на 127.0.0.1:8765."""

from __future__ import annotations

import logging

logger = logging.getLogger("time_tracker.api")

BIND_HOST = "127.0.0.1"
BIND_PORT = 8765


def main(*, instance_name: str | None = None) -> None:
    from time_tracker.logging_config import setup_logging

    handler = setup_logging()
    from time_tracker.api.process import SingleInstanceError, SingleInstanceLock

    lock = SingleInstanceLock(instance_name)
    try:
        try:
            lock.acquire()
        except SingleInstanceError as exc:
            logger.error("Повторный запуск backend отклонён: %s", exc)
            raise SystemExit(1) from exc
        import uvicorn

        from time_tracker.api.app import create_app

        app = create_app()
        uvicorn.run(app, host=BIND_HOST, port=BIND_PORT, log_level="info")
    finally:
        lock.release()
        handler.close()


if __name__ == "__main__":
    main()
