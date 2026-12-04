"""Ошибки приложения со стабильными машиночитаемыми кодами."""

from __future__ import annotations

from typing import Any


class TimeTrackerError(Exception):
    status_code = 409
    code = "TIME_TRACKER_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.details = details or {}


class ValidationError(TimeTrackerError):
    status_code = 422
    code = "VALIDATION_ERROR"


class BadRequestError(TimeTrackerError):
    status_code = 400
    code = "BAD_REQUEST"


class NotFoundError(TimeTrackerError):
    status_code = 404
    code = "NOT_FOUND"


class ConflictError(TimeTrackerError):
    status_code = 409
    code = "CONFLICT"
