from __future__ import annotations

import asyncio
from html import escape
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from .. import config
from ..errors import api_error
from ..services.providers import (
    OAUTH_PROVIDERS,
    build_authorize_url,
    clear_oauth_state,
    disconnect_provider,
    exchange_oauth_code,
    get_provider_status,
    save_provider_credentials,
    sync_provider,
)

router = APIRouter(prefix="/api/providers", tags=["providers"])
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
    except Exception as exc:
        raise api_error(400, "OAUTH_AUTHORIZE_FAILED", str(exc), reason=str(exc)) from exc
    return {"authorize_url": url, "redirect_uri": redirect_uri}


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
        return HTMLResponse(f"<h3>Ukjent leverandør: {safe_provider}.</h3>", status_code=400)
    if error:
        clear_oauth_state(provider)
        return HTMLResponse(f"<h3>OAuth-feil for {safe_provider}: {escape(error)}</h3>", status_code=400)
    if not code:
        clear_oauth_state(provider)
        return HTMLResponse(f"<h3>Mangler autorisasjonskode fra {safe_provider}.</h3>", status_code=400)
    try:
        frontend_origin = await exchange_oauth_code(provider, code=code, state=state)
    except Exception as exc:
        return HTMLResponse(
            f"<h3>Kunne ikke fullføre innlogging for {safe_provider}: {escape(str(exc))}</h3>",
            status_code=400,
        )

    cleaned_origin = (frontend_origin or "").strip().rstrip("/")
    if cleaned_origin and not config.settings.is_allowed_origin(cleaned_origin):
        return HTMLResponse("<h3>Ugyldig redirect-mål.</h3>", status_code=400)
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
        except Exception as exc:
            raise api_error(
                502,
                "PROVIDER_SYNC_FAILED",
                f"Sync from {provider} failed: {exc}",
                provider=provider,
                reason=str(exc),
            ) from exc


@router.delete("/{provider}")
def remove_provider(provider: str) -> dict[str, bool]:
    if provider not in OAUTH_PROVIDERS:
        raise api_error(404, "UNKNOWN_PROVIDER", f"Unknown provider: {provider}.", provider=provider)
    disconnect_provider(provider)
    return {"disconnected": True}
