from __future__ import annotations

import asyncio
import logging
from html import escape
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from .. import config
from ..errors import DomainError, OAuthCallbackError, api_error
from ..services.providers import (
    OAUTH_PROVIDERS,
    build_authorize_url,
    disconnect_provider,
    exchange_oauth_code,
    get_provider_status,
    pop_oauth_state_frontend,
    save_provider_credentials,
    sync_provider,
)

router = APIRouter(prefix="/api/providers", tags=["providers"])
logger = logging.getLogger(__name__)
_SYNC_LOCKS: dict[str, asyncio.Lock] = {}


def _get_sync_lock(provider: str) -> asyncio.Lock:
    lock = _SYNC_LOCKS.get(provider)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[provider] = lock
    return lock


class ProviderCredentialsIn(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    api_key: str = ""


def _callback_url(request: Request, provider: str) -> str:
    public_base = (config.settings.public_api_base_url or "").strip().rstrip("/")
    if public_base:
        return f"{public_base}/api/providers/{provider}/callback"
    base = str(request.base_url).rstrip("/").replace("://127.0.0.1", "://localhost")
    return f"{base}/api/providers/{provider}/callback"


@router.get("")
def list_providers(request: Request) -> list[dict[str, Any]]:
    out = []
    for p in OAUTH_PROVIDERS:
        st = get_provider_status(p)
        if st["auth_type"] == "oauth2":
            st["redirect_uri"] = _callback_url(request, p)
        out.append(st)
    return out


@router.post("/{provider}/credentials")
def update_credentials(provider: str, body: ProviderCredentialsIn) -> dict[str, Any]:
    if provider not in OAUTH_PROVIDERS:
        raise api_error(404, "UNKNOWN_PROVIDER", f"Unknown provider: {provider}.", provider=provider)
    return save_provider_credentials(
        provider,
        client_id=body.client_id,
        client_secret=body.client_secret,
        api_key=body.api_key,
    )


@router.get("/{provider}/authorize")
def get_authorize_url(
    provider: str,
    request: Request,
    frontend_origin: str = Query(default=""),
) -> dict[str, str]:
    if provider not in OAUTH_PROVIDERS:
        raise api_error(404, "UNKNOWN_PROVIDER", f"Unknown provider: {provider}.", provider=provider)
    if frontend_origin.strip() and not config.settings.is_allowed_origin(frontend_origin):
        raise api_error(400, "INVALID_FRONTEND_ORIGIN", "Disallowed frontend_origin.")
    redirect_uri = _callback_url(request, provider)
    try:
        url = build_authorize_url(provider, redirect_uri=redirect_uri, frontend_origin=frontend_origin)
    except DomainError as exc:
        raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc
    except Exception as exc:
        logger.warning("OAuth authorize failed for %s (%s): %s", provider, type(exc).__name__, str(exc)[:250])
        raise api_error(
            400,
            "OAUTH_AUTHORIZE_FAILED",
            "Could not start authorization.",
            reason=type(exc).__name__,
        ) from exc
    return {"authorize_url": url, "redirect_uri": redirect_uri}


def _oauth_error_response(origin: str, provider: str, code: str, fallback_text: str):
    cleaned_origin = (origin or "").strip().rstrip("/")
    if cleaned_origin and config.settings.is_allowed_origin(cleaned_origin):
        return RedirectResponse(url=f"{cleaned_origin}/?oauth_error={code}&provider={provider}")
    return HTMLResponse(f"<h3>{escape(fallback_text)}</h3>", status_code=400)


@router.get("/{provider}/callback", include_in_schema=False)
async def oauth_callback(
    provider: str,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    # Every value below comes from the query string or the URL path, so it must be
    # HTML-escaped before it is reflected into the page (reflected XSS otherwise).
    safe_provider = escape(provider)
    if provider not in OAUTH_PROVIDERS:
        return HTMLResponse(f"<h3>Unknown provider: {safe_provider}.</h3>", status_code=400)
    if error:
        saved_origin = pop_oauth_state_frontend(provider, state)
        if saved_origin is None:
            return HTMLResponse(f"<h3>Could not complete sign-in for {safe_provider}.</h3>", status_code=400)
        return _oauth_error_response(
            saved_origin,
            provider,
            "OAUTH_PROVIDER_ERROR",
            f"Could not complete sign-in for {provider}.",
        )
    if not code:
        saved_origin = pop_oauth_state_frontend(provider, state)
        if saved_origin is None:
            return HTMLResponse(f"<h3>Could not complete sign-in for {safe_provider}.</h3>", status_code=400)
        return _oauth_error_response(
            saved_origin,
            provider,
            "OAUTH_MISSING_CODE",
            f"Could not complete sign-in for {provider}.",
        )
    try:
        frontend_origin = await exchange_oauth_code(provider, code=code, state=state)
    except OAuthCallbackError as exc:
        return _oauth_error_response(
            exc.frontend_origin,
            provider,
            exc.code,
            f"Could not complete sign-in for {provider}.",
        )
    except DomainError as exc:
        logger.warning("OAuth callback domain error for %s (%s): %s", provider, exc.code, exc.message)
        return HTMLResponse(
            f"<h3>Could not complete sign-in for {safe_provider}.</h3>",
            status_code=400,
        )
    except Exception as exc:
        logger.warning("OAuth callback unexpected error for %s (%s): %s", provider, type(exc).__name__, exc)
        return HTMLResponse(
            f"<h3>Could not complete sign-in for {safe_provider}.</h3>",
            status_code=400,
        )

    cleaned_origin = (frontend_origin or "").strip().rstrip("/")
    if cleaned_origin and not config.settings.is_allowed_origin(cleaned_origin):
        return HTMLResponse("<h3>Invalid redirect target.</h3>", status_code=400)
    target = f"{cleaned_origin}/?oauth_connected={provider}" if cleaned_origin else f"/?oauth_connected={provider}"
    return RedirectResponse(url=target)


@router.post("/{provider}/sync")
async def trigger_provider_sync(provider: str, days_back: int = Query(default=30, ge=1, le=3650)) -> dict[str, Any]:
    if provider not in OAUTH_PROVIDERS:
        raise api_error(404, "UNKNOWN_PROVIDER", f"Unknown provider: {provider}.", provider=provider)
    lock = _get_sync_lock(provider)
    if lock.locked():
        raise api_error(409, "SYNC_ALREADY_RUNNING", f"Sync for {provider} is already in progress.", provider=provider)
    async with lock:
        try:
            return await sync_provider(provider, days_back=days_back)
        except DomainError as exc:
            raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc
        except Exception as exc:
            logger.warning("Provider sync failed for %s (%s): %s", provider, type(exc).__name__, str(exc)[:300])
            exc_type = type(exc).__name__
            raise api_error(
                502,
                "PROVIDER_SYNC_FAILED",
                f"Sync from {provider} failed ({exc_type}).",
                provider=provider,
                reason=exc_type,
            ) from exc


@router.delete("/{provider}")
def remove_provider(provider: str) -> dict[str, bool]:
    if provider not in OAUTH_PROVIDERS:
        raise api_error(404, "UNKNOWN_PROVIDER", f"Unknown provider: {provider}.", provider=provider)
    disconnect_provider(provider)
    return {"disconnected": True}
