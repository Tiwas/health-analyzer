from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter
from starlette.concurrency import run_in_threadpool

from .. import config
from ..db import get_conn
from ..errors import api_error
from ..models import ApiKeyUpdateIn, PrivacySettingsIn, SyncRequest
from ..services.garmin_api import GarminPersonalApiService
from ..services.parsers import parse_activity_file
from ..services.priority import detect_and_resolve_overlaps, get_source_priorities, save_source_priorities
from ..services.sample_data import clear_demo_data, has_demo_data, seed_demo_data_if_empty
from .providers import _get_sync_lock

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


@router.get("/status")
def get_status() -> dict[str, Any]:
    svc = GarminPersonalApiService()
    with get_conn() as conn:
        last_sync_row = conn.execute("SELECT value FROM app_settings WHERE key = 'last_sync_at'").fetchone()
        priv_row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()
        act_count = conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
        alpha_count = conn.execute("SELECT COUNT(*) FROM activities WHERE device_type = 'alpha'").fetchone()[0]

    demo_active = has_demo_data()
    privacy = json.loads(priv_row["value"]) if priv_row else {"enabled": False, "home_lat": None, "home_lon": None, "radius_m": 300.0}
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
        "data_mode": "demo" if demo_active else "personal",
        "privacy_settings": privacy,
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
        except Exception as exc:
            raise api_error(502, "GARMIN_SYNC_FAILED", f"Garmin sync failed: {exc}", reason=str(exc)) from exc
    return result


@router.post("/scan-alpha-folder")
async def scan_alpha_folder(force: bool = False) -> dict[str, Any]:
    alpha_dir = config.settings.alpha_dir_path
    max_upload_mb = config.settings.max_upload_mb
    max_bytes = max(1, max_upload_mb) * 1024 * 1024
    imported: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    warnings: list[str] = []

    for path in sorted(alpha_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() not in (".gpx", ".fit", ".kml", ".kmz", ".tcx"):
            continue
        if path.stat().st_size > max_bytes:
            errors.append(f"{path.name}: Filen overskrider maks størrelse ({max_upload_mb} MB).")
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
            parsed = await run_in_threadpool(parse_activity_file, path.read_bytes(), path.name)
            with get_conn() as conn:
                if exists:
                    # Re-parse upgrade when forced or previously imported without GPS tracks or timestamps/speeds
                    gains_gps = bool(parsed.get("has_gps")) and not bool(exists["has_gps"])
                    if not force and not gains_gps and (parsed.get("duration_sec") or 0.0) <= (exists["duration_sec"] or 0.0):
                        skipped.append(path.name)
                        continue
                    act_id = exists["id"]
                    start_estimated = bool(parsed.get("start_time_estimated"))
                    if start_estimated:
                        warnings.append(f"{path.name}: mangler starttid – estimert tid brukt.")
                    # Keep user-customized `name` intact on forced rescan
                    conn.execute(
                        """
                        UPDATE activities SET
                            device_name = ?, device_type = ?, activity_type = ?,
                            start_time = ?, start_time_estimated = ?, duration_sec = ?, moving_duration_sec = ?,
                            distance_m = ?, elevation_gain_m = ?, elevation_loss_m = ?,
                            avg_speed_mps = ?, max_speed_mps = ?, has_gps = ?,
                            corrected_gain_m = NULL, corrected_loss_m = NULL,
                            is_elevation_corrected = 0, elevation_provider = NULL, is_snapped = 0
                        WHERE id = ?
                        """,
                        (
                            parsed.get("device_name", "Garmin Alpha"),
                            parsed.get("device_type", "alpha"),
                            parsed.get("activity_type", "hunting_dog_track"),
                            parsed["start_time"],
                            1 if start_estimated else 0,
                            parsed.get("duration_sec", 0.0),
                            parsed.get("moving_duration_sec", 0.0),
                            parsed.get("distance_m", 0.0),
                            parsed.get("elevation_gain_m", 0.0),
                            parsed.get("elevation_loss_m", 0.0),
                            parsed.get("avg_speed_mps", 0.0),
                            parsed.get("max_speed_mps", 0.0),
                            1 if parsed.get("has_gps") else 0,
                            act_id,
                        ),
                    )
                    conn.execute("DELETE FROM activity_tracks WHERE activity_id = ? AND merged_from_activity_id IS NULL", (act_id,))
                else:
                    start_estimated = bool(parsed.get("start_time_estimated"))
                    if start_estimated:
                        warnings.append(f"{path.name}: mangler starttid – estimert tid brukt.")
                    cur = conn.execute(
                        """
                        INSERT INTO activities (
                            external_id, source, device_name, device_type, name, activity_type,
                            start_time, start_time_estimated, duration_sec, moving_duration_sec, distance_m,
                            elevation_gain_m, elevation_loss_m, avg_speed_mps, max_speed_mps,
                            avg_hr, max_hr, has_gps
                        ) VALUES (?, 'alpha_gpx', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ext_id,
                            parsed.get("device_name", "Garmin Alpha"),
                            parsed.get("device_type", "alpha"),
                            parsed["name"],
                            parsed.get("activity_type", "hunting_dog_track"),
                            parsed["start_time"],
                            1 if start_estimated else 0,
                            parsed.get("duration_sec", 0.0),
                            parsed.get("moving_duration_sec", 0.0),
                            parsed.get("distance_m", 0.0),
                            parsed.get("elevation_gain_m", 0.0),
                            parsed.get("elevation_loss_m", 0.0),
                            parsed.get("avg_speed_mps", 0.0),
                            parsed.get("max_speed_mps", 0.0),
                            parsed.get("avg_hr"),
                            parsed.get("max_hr"),
                            1 if parsed.get("has_gps") else 0,
                        ),
                    )
                    act_id = cur.lastrowid
                for trk in parsed.get("tracks", []):
                    conn.execute(
                        "INSERT INTO activity_tracks (activity_id, track_name, track_role, color, points_json, waypoints_json, stats_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            act_id,
                            trk["track_name"],
                            trk["track_role"],
                            trk["color"],
                            json.dumps(trk["points"]),
                            json.dumps(trk.get("waypoints", [])),
                            json.dumps(trk.get("stats", {})),
                        ),
                    )
            imported.append(path.name)
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")

    if imported:
        with get_conn() as conn:
            detect_and_resolve_overlaps(conn)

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
    return payload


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
