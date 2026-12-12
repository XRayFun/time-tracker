"""Запуск и проверка фонового backend-процесса.

GUI не обращается к SQLite напрямую: при недоступности REST API он запускает
отдельный процесс backend (uvicorn на 127.0.0.1:8765) и ожидает готовности.
"""

from __future__ import annotations

import os
import subprocess  # noqa: S404 - без shell, фиксированный argv
import sys
import time
from pathlib import Path
from typing import Any

from .api_client import ApiClient, ApiClientError

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def default_backend_command() -> list[str]:
    """Команда запуска backend: python-модуль или собранный exe.

    В сборке (dist/ui/ui.exe) backend лежит рядом как ../backend/backend.exe;
    если sibling найден — используется он, иначе fallback на текущий exe.
    """
    if getattr(sys, "frozen", False):
        sibling = (
            Path(sys.executable).resolve().parent.parent / "backend" / "backend.exe"
        )
        if sibling.is_file():
            return [str(sibling)]
        return [sys.executable, "--time-tracker-api"]
    return [sys.executable, "-m", "time_tracker.api"]


class BackendProcess:
    """Проверка /health и подъём отдельного backend-процесса при необходимости."""

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        *,
        command: list[str] | None = None,
        startup_timeout: float = 30.0,
        poll_interval: float = 0.5,
        start_local: bool = True,
    ) -> None:
        self.base_url = base_url
        self.token = token
        self.command = command or default_backend_command()
        self.startup_timeout = startup_timeout
        self.poll_interval = poll_interval
        self.start_local = start_local
        self.process: subprocess.Popen[Any] | None = None

    def make_client(self) -> ApiClient:
        return ApiClient(self.base_url, self.token)

    def is_healthy(self) -> bool:
        """Быстрая проверка /health; False при недоступности backend."""
        try:
            self.make_client().health()
        except ApiClientError:
            return False
        return True

    def ensure_running(self) -> bool:
        """Вернуть True, если backend доступен (запущен уже или поднят здесь)."""
        if self.is_healthy():
            return True
        if not self.start_local:
            return False
        self.process = self._spawn()
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self.is_healthy():
                return True
            if self.process.poll() is not None:
                return False
            time.sleep(self.poll_interval)
        return self.is_healthy()

    def _spawn(self) -> subprocess.Popen[Any]:
        creationflags = CREATE_NO_WINDOW if os.name == "nt" else 0
        return subprocess.Popen(  # noqa: S603 - argv без shell
            self.command,
            shell=False,
            creationflags=creationflags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def terminate(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - редкий случай
                self.process.kill()
        self.process = None
