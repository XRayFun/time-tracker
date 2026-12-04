"""Одноэкземплярная блокировка backend-процесса.

На Windows используется именованный мьютекс через ctypes (stdlib);
на других платформах — localhost-порт-лок на нестандартном внутреннем
порту. Acquire неблокирующий: второй экземпляр backend отклоняется.
"""

from __future__ import annotations

import contextlib
import os
import socket
import sys
from typing import Iterator

MUTEX_NAME = "Local\\time-tracker-backend-single-instance"
_FALLBACK_PORT = 8764


class SingleInstanceError(RuntimeError):
    """Второй экземпляр backend уже запущен."""


class SingleInstanceLock:
    """Одноэкземплярная блокировка; использовать как контекстный менеджер."""

    def __init__(self, name: str | None = None) -> None:
        self.name = name or MUTEX_NAME
        self._mutex_handle: object | None = None
        self._sock: socket.socket | None = None
        self._acquired = False

    def acquire(self) -> None:
        if self._acquired:
            return
        if sys.platform == "win32":
            self._acquire_windows_mutex()
        else:
            self._acquire_port_lock()
        self._acquired = True

    def release(self) -> None:
        if not self._acquired:
            return
        if sys.platform == "win32" and self._mutex_handle is not None:
            _close_windows_mutex(self._mutex_handle)
            self._mutex_handle = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None
        self._acquired = False

    def _acquire_windows_mutex(self) -> None:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_wchar_p,
        ]
        ERROR_ALREADY_EXISTS = 183
        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            raise SingleInstanceError(
                "CreateMutexW failed with error %d" % (kernel32.GetLastError() or -1)
            )
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            _close_windows_mutex(handle)
            raise SingleInstanceError(
                "Backend already running (mutex %s exists)" % self.name
            )
        self._mutex_handle = handle

    def _acquire_port_lock(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", _FALLBACK_PORT))
            sock.listen(1)
        except OSError:
            sock.close()
            raise SingleInstanceError(
                "Backend already running (port %d busy)" % _FALLBACK_PORT
            ) from None
        self._sock = sock

    def __enter__(self) -> "SingleInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _close_windows_mutex(handle: object) -> None:
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    with contextlib.suppress(OSError):
        kernel32.CloseHandle(handle)


def is_already_running() -> bool:
    """Проверка без удержания блокировки (быстрый зонд)."""
    try:
        with SingleInstanceLock():
            return False
    except SingleInstanceError:
        return True


__all__ = ["SingleInstanceError", "SingleInstanceLock", "is_already_running", "MUTEX_NAME"]

# os импортирован для будущего расширения (PID-файл), не для текущей логики
_ = os
