from __future__ import annotations

from typing import Any

from fastapi import HTTPException


class DomainError(Exception):
    """Structured domain exception carrying an i18n error code, English fallback, and optional params."""

    def __init__(self, code: str, message: str, status_code: int = 400, **params: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.params = params


class OAuthCallbackError(DomainError):
    """OAuth callback failure carrying the validated frontend origin for localized error redirects."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        frontend_origin: str = "",
        status_code: int = 400,
        **params: Any,
    ) -> None:
        super().__init__(code, message, status_code=status_code, **params)
        self.frontend_origin = frontend_origin


def structured_msg(
    code: str,
    message: str,
    **params: Any,
) -> dict[str, Any]:
    """Build a structured i18n message/warning/error object with an English fallback."""
    payload: dict[str, Any] = {"code": code, "message": message}
    if params:
        payload["params"] = params
    return payload


def error_payload(
    code: str,
    message: str,
    **params: Any,
) -> dict[str, Any]:
    """Build a canonical JSON error response body matching FastAPI HTTPException detail format."""
    return {"detail": {"code": code, "params": params, "message": message}}


def api_error(
    status_code: int,
    code: str,
    message: str,
    **params: Any,
) -> HTTPException:
    """Return an HTTPException carrying a structured i18n error code, params, and English fallback."""
    return HTTPException(
        status_code=status_code,
        detail=error_payload(code, message, **params)["detail"],
    )
