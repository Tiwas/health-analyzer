from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter
from starlette.concurrency import run_in_threadpool

from .. import config
from ..db import get_conn, replace_own_activity_tracks, upsert_parsed_activity
from ..errors import DomainError, api_error, structured_msg
from ..models import ApiKeyUpdateIn, AutoSyncSettingsIn, DataModeUpdateIn, PrivacySettingsIn, SyncRequest
from ..services.auto_sync import (
    get_sync_lock as _get_sync_lock,
    has_any_connected_source,
    load_auto_sync_settings,
    save_auto_sync_settings,
    sync_all_connected,
)
from ..services.garmin_api import GarminPersonalApiService
from ..services.privacy import get_or_create_privacy_salt, load_privacy_settings
from ..services.priority import detect_and_resolve_overlaps, get_source_priorities, save_source_priorities
from ..services.sample_data import (
    auto_switch_personal_notice,
    clear_demo_data,
    ensure_personal_mode_on_write,
    get_data_mode,
    has_demo_data,
    seed_demo_data_if_empty,
    set_data_mode,
)
from ..uploads import parse_activity_path_async

router = APIRouter(prefix="/api/settings", tags=["settings"])
logger = logging.getLogger(__name__)


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 4:
        return "*" * len(key)
    return f"****{key[-4:]}"


@router.get("/status")
def get_status() -> dict[str, Any]:
    svc = GarminPersonalApiService()
    with get_conn() as conn:
        last_sync_row = conn.execute("SELECT value FROM app_settings WHERE key = 'last_sync_at'").fetchone()
        privacy = load_privacy_settings(conn)
        auto_sync = load_auto_sync_settings(conn)
        demo_active = has_demo_data(conn)
        data_mode = get_data_mode(conn)
        src_clause = "source = 'demo'" if data_mode == "demo" else "source != 'demo'"
        act_count = conn.execute(f"SELECT COUNT(*) FROM activities WHERE {src_clause}").fetchone()[0]
        alpha_count = conn.execute(
            f"SELECT COUNT(*) FROM activities WHERE device_type = 'alpha' AND {src_clause}"
        ).fetchone()[0]

    return {
        "garmin_api_configured": svc.is_configured(),
        "garmin_api_key_masked": _mask_key(svc.api_key),
        "garmin_api_base_url": svc.base_url,
        "last_sync_at": last_sync_row["value"] if last_sync_row else None,
        "alpha_import_dir": str(config.settings.alpha_dir_path),
        "valhalla_base_url": config.settings.valhalla_base_url,
        "activities_count": act_count,
        "alpha_activities_count": alpha_count,
        "has_demo_data": demo_active,
        "data_mode": data_mode,
        "privacy_settings": privacy,
        "auto_sync": auto_sync,
        "any_source_connected": has_any_connected_source(),
    }


@router.post("/api-key")
def save_api_key(body: ApiKeyUpdateIn) -> dict[str, Any]:
    key = body.api_key.strip()
    with get_conn() as conn:
        if key:
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES ('garmin_api_key', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key,),
            )
        else:
            conn.execute("DELETE FROM app_settings WHERE key = 'garmin_api_key'")
    demo_cleared = clear_demo_data() if (key and body.clear_demo) else None
    return {"configured": bool(key), "masked": _mask_key(key), "demo_cleared": demo_cleared}


@router.post("/sync")
async def trigger_garmin_sync(req: SyncRequest) -> dict[str, Any]:
    svc = GarminPersonalApiService()
    if not svc.is_configured():
        raise api_error(
            400,
            "GARMIN_KEY_NOT_CONFIGURED",
            "Garmin Personal API key is not configured.",
        )
    lock = _get_sync_lock("garmin")
    if lock.locked():
        raise api_error(409, "SYNC_ALREADY_RUNNING", "Sync for garmin is already in progress.", provider="garmin")
    async with lock:
        try:
            result = await svc.sync_recent_data(days_back=req.days_back, include_fit_files=req.include_fit_files)
        except DomainError as exc:
            raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc
        except Exception as exc:
            logger.warning("Garmin sync failed (%s): %s", type(exc).__name__, str(exc)[:250])
            raise api_error(
                502,
                "GARMIN_SYNC_FAILED",
                "Garmin sync failed.",
                reason=type(exc).__name__,
            ) from exc
    return result


@router.post("/scan-alpha-folder")
async def scan_alpha_folder(force: bool = False) -> dict[str, Any]:
    alpha_dir = config.settings.alpha_dir_path
    max_upload_mb = config.settings.max_upload_mb
    max_bytes = max(1, max_upload_mb) * 1024 * 1024
    imported: list[str] = []
    skipped: list[str] = []
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    for path in sorted(alpha_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() not in (".gpx", ".fit", ".kml", ".kmz", ".tcx"):
            continue
        if path.stat().st_size > max_bytes:
            errors.append(
                structured_msg(
                    "SCAN_FILE_TOO_LARGE",
                    f"{path.name}: File exceeds maximum allowed size ({max_upload_mb} MB).",
                    filename=path.name,
                    max_mb=max_upload_mb,
                )
            )
            continue
        ext_id = f"folder_{path.name}"
        with get_conn() as conn:
            exists = conn.execute(
                "SELECT id, duration_sec, avg_speed_mps, has_gps FROM activities WHERE external_id = ?",
                (ext_id,),
            ).fetchone()
            if exists and not force and (exists["duration_sec"] or 0.0) > 0 and (exists["has_gps"] or 0) == 1:
                skipped.append(path.name)
                continue
        try:
            parsed = await parse_activity_path_async(path)
            with get_conn() as conn:
                if exists:
                    # Re-parse upgrade when forced or previously imported without GPS tracks or timestamps/speeds
                    gains_gps = bool(parsed.get("has_gps")) and not bool(exists["has_gps"])
                    if not force and not gains_gps and (parsed.get("duration_sec") or 0.0) <= (exists["duration_sec"] or 0.0):
                        skipped.append(path.name)
                        continue
                start_estimated = bool(parsed.get("start_time_estimated"))
                if start_estimated:
                    warnings.append(
                        structured_msg(
                            "MISSING_START_TIME",
                            f"{path.name}: Missing start time – using estimated timestamp.",
                            name=path.name,
                        )
                    )
                act_id = upsert_parsed_activity(
                    conn,
                    parsed,
                    external_id=ext_id,
                    preserve_name_on_update=True,
                    reset_corrections_on_update=bool(exists),
                )
                replace_own_activity_tracks(conn, act_id, parsed.get("tracks", []))
            imported.append(path.name)
        except DomainError as exc:
            err_params = dict(exc.params)
            err_params.setdefault("filename", path.name)
            errors.append(structured_msg(exc.code, f"{path.name}: {exc.message}", **err_params))
        except Exception as exc:
            errors.append(
                structured_msg(
                    "SCAN_PARSE_ERROR",
                    f"{path.name}: {exc}",
                    filename=path.name,
                    reason=str(exc),
                )
            )

    if imported:
        with get_conn() as conn:
            detect_and_resolve_overlaps(conn)
            if ensure_personal_mode_on_write(conn):
                warnings.append(auto_switch_personal_notice())

    return {"folder": str(alpha_dir), "imported": imported, "skipped": skipped, "errors": errors, "warnings": warnings}


@router.post("/privacy")
def update_privacy_settings(cfg: PrivacySettingsIn) -> dict[str, Any]:
    payload = cfg.model_dump()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES ('privacy_settings', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(payload),),
        )
        if cfg.enabled:
            get_or_create_privacy_salt(conn)
    return payload


@router.put("/auto-sync")
def update_auto_sync(body: AutoSyncSettingsIn) -> dict[str, Any]:
    return save_auto_sync_settings(body.interval_hours)


@router.post("/sync-all")
async def trigger_sync_all(req: SyncRequest | None = None) -> dict[str, Any]:
    days_back = req.days_back if req is not None else 7
    include_fit = req.include_fit_files if req is not None else True
    return await sync_all_connected(days_back=days_back, include_fit_files=include_fit)


@router.put("/data-mode")
def update_data_mode(body: DataModeUpdateIn) -> dict[str, Any]:
    try:
        return set_data_mode(body.mode)
    except DomainError as exc:
        raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc


@router.post("/reset-demo")
def reset_demo_data() -> dict[str, Any]:
    seeded = seed_demo_data_if_empty(force=True)
    return {"seeded": seeded}


@router.post("/clear-demo")
def remove_demo_data() -> dict[str, Any]:
    return clear_demo_data()


@router.get("/priorities")
def read_priorities() -> dict[str, list[str]]:
    return get_source_priorities()


@router.post("/priorities")
def update_priorities(priorities: dict[str, list[str]]) -> dict[str, list[str]]:
    return save_source_priorities(priorities)
