from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import config
from ..db import get_conn
from ..errors import DomainError, structured_msg
from .garmin_api import GarminPersonalApiService
from .providers import OAUTH_PROVIDERS, get_provider_status, sync_provider

logger = logging.getLogger(__name__)

ALLOWED_AUTO_SYNC_HOURS: tuple[int, ...] = (0, 1, 3, 6, 12, 24)
_POLL_TICK_S = 60.0
_SYNC_LOCKS: dict[str, asyncio.Lock] = {}


def get_sync_lock(source: str) -> asyncio.Lock:
    """Return the shared per-source asyncio lock preventing concurrent syncs of the same provider."""
    lock = _SYNC_LOCKS.get(source)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[source] = lock
    return lock


def _coerce_interval_hours(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 0
    return val if val in ALLOWED_AUTO_SYNC_HOURS else 0


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def load_auto_sync_settings(conn: Any | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Load scheduled auto-sync interval and timestamps from app_settings (falling back to env default)."""
    if conn is None:
        with get_conn() as c:
            return load_auto_sync_settings(c, now=now)

    row = conn.execute("SELECT value FROM app_settings WHERE key = 'auto_sync_settings'").fetchone()
    if row:
        try:
            parsed = json.loads(row["value"])
            interval_hours = _coerce_interval_hours(parsed.get("interval_hours") if isinstance(parsed, dict) else 0)
        except Exception:
            interval_hours = 0
    else:
        interval_hours = _coerce_interval_hours(config.settings.auto_sync_interval_hours)

    last_row = conn.execute("SELECT value FROM app_settings WHERE key = 'last_auto_sync_at'").fetchone()
    last_auto_sync_at = str(last_row["value"]) if last_row and last_row["value"] else None
    last_manual_row = conn.execute("SELECT value FROM app_settings WHERE key = 'last_sync_at'").fetchone()
    last_sync_at = str(last_manual_row["value"]) if last_manual_row and last_manual_row["value"] else None

    current = now or datetime.now(timezone.utc)
    next_auto_sync_at: str | None = None
    if interval_hours > 0:
        ref = _parse_iso_utc(last_auto_sync_at) or _parse_iso_utc(last_sync_at)
        if ref is None:
            next_auto_sync_at = current.isoformat()
        else:
            candidate = ref + timedelta(hours=interval_hours)
            next_auto_sync_at = (candidate if candidate > current else current).isoformat()

    return {
        "interval_hours": interval_hours,
        "last_auto_sync_at": last_auto_sync_at,
        "next_auto_sync_at": next_auto_sync_at,
    }


def save_auto_sync_settings(interval_hours: int) -> dict[str, Any]:
    valid_hours = _coerce_interval_hours(interval_hours)
    payload = json.dumps({"interval_hours": valid_hours})
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES ('auto_sync_settings', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (payload,),
        )
        return load_auto_sync_settings(conn)


def has_any_connected_source() -> bool:
    if GarminPersonalApiService().is_configured():
        return True
    for provider in OAUTH_PROVIDERS:
        if get_provider_status(provider)["connected"]:
            return True
    return False


def is_auto_sync_due(*, now: datetime | None = None) -> bool:
    current = now or datetime.now(timezone.utc)
    with get_conn() as conn:
        cfg = load_auto_sync_settings(conn, now=current)
        interval_hours = cfg["interval_hours"]
        if interval_hours <= 0:
            return False
        last_dt = _parse_iso_utc(cfg["last_auto_sync_at"])
        if last_dt is None:
            last_row = conn.execute("SELECT value FROM app_settings WHERE key = 'last_sync_at'").fetchone()
            last_dt = _parse_iso_utc(str(last_row["value"]) if last_row and last_row["value"] else None)
    if last_dt is None:
        return True
    return (current - last_dt) >= timedelta(hours=interval_hours)


async def sync_all_connected(days_back: int = 7, include_fit_files: bool = True) -> dict[str, Any]:
    """Run incremental sync across Garmin Personal API (if configured) and all connected providers."""
    synced_sources: list[str] = []
    skipped_sources: list[str] = []
    errors: list[dict[str, Any]] = []

    garmin_svc = GarminPersonalApiService()
    if garmin_svc.is_configured():
        lock = get_sync_lock("garmin")
        if lock.locked():
            skipped_sources.append("garmin_api")
        else:
            async with lock:
                try:
                    res = await garmin_svc.sync_recent_data(days_back=days_back, include_fit_files=include_fit_files)
                    synced_sources.append("garmin_api")
                    if isinstance(res, dict) and res.get("errors"):
                        errors.extend(res["errors"])
                except DomainError as exc:
                    errors.append(structured_msg(exc.code, exc.message, **exc.params))
                except Exception as exc:
                    logger.warning("Auto-sync Garmin failed (%s): %s", type(exc).__name__, str(exc)[:250])
                    errors.append(
                        structured_msg(
                            "GARMIN_SYNC_FAILED",
                            "Garmin sync failed.",
                            reason=type(exc).__name__,
                        )
                    )

    for provider in OAUTH_PROVIDERS:
        if not get_provider_status(provider)["connected"]:
            continue
        lock = get_sync_lock(provider)
        if lock.locked():
            skipped_sources.append(provider)
            continue
        async with lock:
            try:
                res = await sync_provider(provider, days_back=days_back)
                synced_sources.append(provider)
                if isinstance(res, dict) and res.get("errors"):
                    errors.extend(res["errors"])
            except DomainError as exc:
                errors.append(structured_msg(exc.code, exc.message, **exc.params))
            except Exception as exc:
                logger.warning("Auto-sync %s failed (%s): %s", provider, type(exc).__name__, str(exc)[:250])
                errors.append(
                    structured_msg(
                        "PROVIDER_SYNC_FAILED",
                        f"Sync from {provider} failed.",
                        provider=provider,
                        reason=type(exc).__name__,
                    )
                )

    now_iso = datetime.now(timezone.utc).isoformat()
    if synced_sources or errors:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES ('last_auto_sync_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (now_iso,),
            )
            if synced_sources:
                conn.execute(
                    "INSERT INTO app_settings(key, value) VALUES ('last_sync_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (now_iso,),
                )

    return {
        "synced_sources": synced_sources,
        "skipped_sources": skipped_sources,
        "errors": errors,
        "last_sync_at": now_iso if synced_sources else None,
    }


async def auto_sync_loop() -> None:
    """Periodic background scheduler that triggers incremental sync when the configured interval elapses."""
    while True:
        try:
            await asyncio.sleep(_POLL_TICK_S)
            if is_auto_sync_due() and has_any_connected_source():
                logger.info("Scheduled auto-sync triggered.")
                await sync_all_connected(days_back=7, include_fit_files=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Auto-sync loop iteration failed (%s): %s", type(exc).__name__, str(exc)[:250])
