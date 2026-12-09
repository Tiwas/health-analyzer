from __future__ import annotations

from typing import Any

from fastapi import HTTPException


def api_error(
    status_code: int,
    code: str,
    message: str,
    **params: Any,
) -> HTTPException:
    """Return an HTTPException carrying a structured i18n error code, params, and English fallback."""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "params": params, "message": message},
    )
