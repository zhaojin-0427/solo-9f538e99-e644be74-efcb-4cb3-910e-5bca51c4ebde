"""业务错误与统一错误响应。"""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """带 HTTP 状态码、机器可读错误码和明细的业务异常。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or []


class NotFoundError(ApiError):
    def __init__(self, code: str, message: str, details: list[dict[str, Any]] | None = None) -> None:
        super().__init__(404, code, message, details)


class ConflictError(ApiError):
    def __init__(self, code: str, message: str, details: list[dict[str, Any]] | None = None) -> None:
        super().__init__(409, code, message, details)


class ForbiddenError(ApiError):
    def __init__(self, code: str, message: str, details: list[dict[str, Any]] | None = None) -> None:
        super().__init__(403, code, message, details)
