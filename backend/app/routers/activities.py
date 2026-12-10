from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile

from .. import config
from ..db import get_conn, replace_own_activity_tracks, upsert_parsed_activity
from ..errors import DomainError, api_error, structured_msg
from ..uploads import parse_activity_file_async, read_upload_bytes
from ..models import CorrectionRequest, SegmentStatsRequest
from ..services.elevation import correct_track_elevations
from ..services.geo import (
    apply_privacy_mask,
    compute_elevation_stats,
    effective_privacy_radius,
    filter_gps_outliers_and_smooth,
    haversine_m,
    is_point_in_privacy_zone,
    privacy_anchors,
    rezero_track_distances,
)
from ..services.priority import detect_and_resolve_overlaps, merge_activities_tracks
from ..services.routing import snap_gps_track_valhalla
from ..services.sample_data import auto_switch_personal_notice, ensure_personal_mode_on_write, get_data_mode

router = APIRouter(prefix="/api/activities", tags=["activities"])

_PRIVACY_SENSITIVE_TOKENS = frozenset({
    "lat",
    "lon",
    "lng",
    "latitude",
    "longitude",
    "latlng",
    "lonlat",
    "polyline",
    "coordinates",
    "coordinate",
    "coords",
    "geohash",
    "bbox",
    "bounds",
    "location",
    "geojson",
    "geometry",
})
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")


def _is_sensitive_metadata_key(key: str) -> bool:
    lowered = key.strip().lower()
    if lowered == "map":
        return True
    tokens = {tok.lower() for tok in _CAMEL_SPLIT_RE.findall(key)}
    return bool(tokens & _PRIVACY_SENSITIVE_TOKENS)


def _sanitize_raw_metadata(value: Any) -> Any:
    """Recursively strip coordinate, polyline, and location fields from raw_metadata."""
    if isinstance(value, dict):
        return {
            k: _sanitize_raw_metadata(v)
            for k, v in value.items()
            if not _is_sensitive_metadata_key(str(k))
        }
    if isinstance(value, list):
        return [_sanitize_raw_metadata(item) for item in value]
    return value


def _row_to_summary(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["has_gps"] = bool(d.get("has_gps"))
    d["is_snapped"] = bool(d.get("is_snapped"))
    d["is_elevation_corrected"] = bool(d.get("is_elevation_corrected"))
    d["start_time_estimated"] = bool(d.get("start_time_estimated"))
    d["is_duplicate_hidden"] = bool(d.get("is_duplicate_hidden"))
    return d


def _load_privacy_config(conn: Any) -> dict[str, Any]:
    priv_row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()
    return json.loads(priv_row["value"]) if priv_row else {}


def _mask_track_payload(
    pts: list[dict[str, Any]],
    snapped: list[dict[str, Any]] | None,
    wpts: list[dict[str, Any]],
    privacy_cfg: dict[str, Any],
    apply_privacy: bool | None,
    activity_id: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Apply consistent privacy-zone masking shared by activity detail and segment stats."""
    privacy_enabled = bool(privacy_cfg.get("enabled"))
    if not (privacy_enabled and (apply_privacy is not False)):
        return pts, snapped, wpts
    r_m = effective_privacy_radius(float(privacy_cfg.get("radius_m", 300.0)), activity_id)
    home_lat = privacy_cfg.get("home_lat")
    home_lon = privacy_cfg.get("home_lon")
    anchors = privacy_anchors(pts, home_lat, home_lon)
    masked_pts = rezero_track_distances(apply_privacy_mask(pts, home_lat, home_lon, r_m, anchors=anchors))
    masked_snapped = (
        rezero_track_distances(apply_privacy_mask(snapped, home_lat, home_lon, r_m, anchors=anchors))
        if snapped
        else None
    )
    masked_wpts = apply_privacy_mask(wpts, home_lat, home_lon, r_m, anchors=anchors)
    return masked_pts, masked_snapped, masked_wpts


@router.get("")
def list_activities(
    response: Response,
    device_type: str | None = Query(default=None),
    activity_type: str | None = Query(default=None),
    search: str | None = Query(default=None),
    include_duplicates: bool = Query(default=False),
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if not include_duplicates:
        clauses.append("COALESCE(is_duplicate_hidden, 0) = 0")
    if device_type and device_type != "all":
        clauses.append("device_type = ?")
        params.append(device_type)
    if activity_type and activity_type != "all":
        clauses.append("activity_type = ?")
        params.append(activity_type)
    if search:
        clauses.append("(name LIKE ? OR device_name LIKE ? OR source LIKE ?)")
        params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])

    with get_conn() as conn:
        mode = get_data_mode(conn)
        if mode == "demo":
            clauses.append("source = 'demo'")
        else:
            clauses.append("source != 'demo'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        count_sql = f"SELECT COUNT(*) AS cnt FROM activities {where}"
        sql = f"""
            SELECT id, external_id, source, device_name, device_type, name, activity_type,
                   start_time, start_time_estimated, duration_sec, moving_duration_sec, distance_m,
                   elevation_gain_m, elevation_loss_m, corrected_gain_m, corrected_loss_m,
                   avg_speed_mps, max_speed_mps, avg_hr, max_hr, calories, avg_cadence, avg_power,
                   training_effect_aerobic, training_effect_anaerobic,
                   has_gps, is_snapped, is_elevation_corrected, elevation_provider,
                   user_promoted_at, overlap_group_id, is_duplicate_hidden
            FROM activities
            {where}
            ORDER BY start_time DESC
            LIMIT ? OFFSET ?
        """
        total = int(conn.execute(count_sql, params).fetchone()["cnt"])
        rows = conn.execute(sql, [*params, limit, offset]).fetchall()
    response.headers["X-Total-Count"] = str(total)
    return [_row_to_summary(r) for r in rows]


@router.get("/{activity_id}")
def get_activity_detail(
    activity_id: int,
    apply_privacy: bool | None = Query(default=None),
) -> dict[str, Any]:
    with get_conn() as conn:
        act = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if not act:
            raise api_error(404, "ACTIVITY_NOT_FOUND", "Activity not found.")
        track_rows = conn.execute(
            "SELECT * FROM activity_tracks WHERE activity_id = ? ORDER BY (merged_from_activity_id IS NOT NULL) ASC, id ASC",
            (activity_id,),
        ).fetchall()
        privacy_cfg = _load_privacy_config(conn)

    summary = _row_to_summary(act)
    raw_meta = {}
    try:
        raw_meta = json.loads(summary.pop("raw_metadata_json", "{}") or "{}")
    except Exception:
        pass

    privacy_active = bool(privacy_cfg.get("enabled")) and (apply_privacy is not False)
    if privacy_active:
        raw_meta = _sanitize_raw_metadata(raw_meta)

    tracks = []
    for tr in track_rows:
        pts = json.loads(tr["points_json"])
        snapped = json.loads(tr["snapped_points_json"]) if tr["snapped_points_json"] else None
        wpts = json.loads(tr["waypoints_json"] or "[]")
        pts, snapped, wpts = _mask_track_payload(pts, snapped, wpts, privacy_cfg, apply_privacy, activity_id=activity_id)
        tracks.append({
            "id": tr["id"],
            "track_name": tr["track_name"],
            "track_role": tr["track_role"],
            "color": tr["color"],
            "points": pts,
            "snapped_points": snapped,
            "waypoints": wpts,
            "stats": json.loads(tr["stats_json"] or "{}"),
        })

    return {**summary, "raw_metadata": raw_meta, "tracks": tracks}


@router.post("/upload")
async def upload_activity_file(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await read_upload_bytes(file)
    try:
        parsed = await parse_activity_file_async(raw, file.filename or "upload.gpx")
    except DomainError as exc:
        raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc
    except Exception as exc:
        raise api_error(400, "FILE_PARSE_FAILED", f"Could not parse file: {exc}", reason=str(exc)) from exc

    ext_id = f"upload_{uuid.uuid4().hex[:12]}"
    start_estimated = bool(parsed.get("start_time_estimated"))
    warnings = (
        [
            structured_msg(
                "MISSING_START_TIME",
                f"{parsed['name']}: Missing start time – using estimated timestamp.",
                name=parsed["name"],
            )
        ]
        if start_estimated
        else []
    )

    with get_conn() as conn:
        act_id = upsert_parsed_activity(conn, parsed, external_id=ext_id)
        replace_own_activity_tracks(conn, act_id, parsed.get("tracks", []))
        detect_and_resolve_overlaps(conn)
        if ensure_personal_mode_on_write(conn):
            warnings.append(auto_switch_personal_notice())

    return {
        "id": act_id,
        "name": parsed["name"],
        "tracks_count": len(parsed.get("tracks", [])),
        "device_type": parsed["device_type"],
        "start_time_estimated": start_estimated,
        "warnings": warnings,
    }


@router.post("/{primary_id}/merge/{secondary_id}")
def merge_overlapping_activity(primary_id: int, secondary_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            return merge_activities_tracks(conn, primary_id, secondary_id)
        except LookupError as exc:
            raise api_error(404, "ACTIVITY_NOT_FOUND", "Activity not found.") from exc
        except DomainError as exc:
            raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc


@router.post("/{activity_id}/promote")
def promote_overlapping_activity(activity_id: int) -> dict[str, Any]:
    """Manually make this overlapping activity the active visible one in its overlap group."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        row = conn.execute("SELECT id, overlap_group_id FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if not row:
            raise api_error(404, "ACTIVITY_NOT_FOUND", "Activity not found.")
        if row["overlap_group_id"]:
            conn.execute(
                "UPDATE activities SET is_duplicate_hidden = 1, user_promoted_at = NULL WHERE overlap_group_id = ?",
                (row["overlap_group_id"],),
            )
        conn.execute(
            "UPDATE activities SET is_duplicate_hidden = 0, user_promoted_at = ? WHERE id = ?",
            (now_iso, activity_id),
        )
    return {"promoted": activity_id, "user_promoted_at": now_iso}


async def _snap_respecting_privacy(
    pts: list[dict[str, Any]],
    mode: str,
    anchors: list[tuple[float, float]],
    radius_m: float,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    """Snap track segments outside the privacy zone via Valhalla, leaving in-zone points raw."""
    if not anchors or radius_m <= 0:
        snapped, ok, msg = await snap_gps_track_valhalla(pts, mode=mode)
        if not ok:
            snapped = filter_gps_outliers_and_smooth(pts)
        if isinstance(msg, str):
            msg = structured_msg("SNAP_SUCCESS" if ok else "SNAP_NO_MATCH", msg)
        return snapped, ok, msg

    runs: list[tuple[bool, list[dict[str, Any]]]] = []
    for p in pts:
        in_priv = is_point_in_privacy_zone(float(p["lat"]), float(p["lon"]), anchors, radius_m)
        if not runs or runs[-1][0] != in_priv:
            runs.append((in_priv, [p]))
        else:
            runs[-1][1].append(p)

    stitched: list[dict[str, Any]] = []
    msgs: list[dict[str, Any]] = []
    any_ok = False
    for in_priv, chunk in runs:
        if in_priv or len(chunk) < 2:
            stitched.extend(dict(p) for p in chunk)
        else:
            snapped_chunk, ok, msg = await snap_gps_track_valhalla(chunk, mode=mode)
            if ok:
                any_ok = True
            else:
                snapped_chunk = filter_gps_outliers_and_smooth(chunk)
            stitched.extend(snapped_chunk)
            if isinstance(msg, str):
                msg = structured_msg("SNAP_SUCCESS" if ok else "SNAP_NO_MATCH", msg)
            msgs.append(msg)

    cum_dist = 0.0
    for i, p in enumerate(stitched):
        if i > 0:
            cum_dist += haversine_m(stitched[i - 1]["lat"], stitched[i - 1]["lon"], p["lat"], p["lon"])
        p["dist_m"] = round(cum_dist, 2)

    return (
        stitched,
        any_ok,
        msgs[-1]
        if msgs
        else structured_msg("SNAP_PRIVACY_ONLY", "No points outside privacy zone to snap."),
    )


@router.post("/{activity_id}/correct")
async def correct_activity(activity_id: int, req: CorrectionRequest) -> dict[str, Any]:
    with get_conn() as conn:
        act = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if not act:
            raise api_error(404, "ACTIVITY_NOT_FOUND", "Activity not found.")
        track_rows = conn.execute(
            "SELECT * FROM activity_tracks WHERE activity_id = ? ORDER BY (merged_from_activity_id IS NOT NULL) ASC, id ASC",
            (activity_id,),
        ).fetchall()
        priv_row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()

    privacy_cfg = json.loads(priv_row["value"]) if priv_row else {}
    privacy_enabled = bool(privacy_cfg.get("enabled"))
    priv_radius_m = effective_privacy_radius(float(privacy_cfg.get("radius_m", 300.0)), activity_id)
    priv_home_lat = privacy_cfg.get("home_lat")
    priv_home_lon = privacy_cfg.get("home_lon")

    messages: list[dict[str, Any]] = []
    track_updates: list[tuple[str, str | None, int]] = []
    primary_gain = act["corrected_gain_m"]
    primary_loss = act["corrected_loss_m"]
    any_snapped_ok = False
    any_ele_ok = False
    primary_ele_provider: str | None = act["elevation_provider"] if "elevation_provider" in act.keys() else None

    for idx, tr in enumerate(track_rows):
        pts = json.loads(tr["points_json"])
        snapped_pts: list[dict[str, Any]] | None = None
        anchors = privacy_anchors(pts, priv_home_lat, priv_home_lon) if privacy_enabled else []

        if req.position_mode == "filter":
            snapped_pts = filter_gps_outliers_and_smooth(pts)
            messages.append(
                structured_msg(
                    "GPS_FILTERED",
                    f"{tr['track_name']}: GPS noise filtered and smoothed ({len(snapped_pts)} pts).",
                    track=tr["track_name"],
                    points=len(snapped_pts),
                )
            )
        elif req.position_mode in ("snap_trail", "snap_bicycle", "snap_road"):
            # Do not force dog tracks onto roads/trails unless primary/handler
            if tr["track_role"] == "dog":
                snapped_pts = filter_gps_outliers_and_smooth(pts)
                messages.append(
                    structured_msg(
                        "DOG_TRACK_FILTERED",
                        f"{tr['track_name']} (dog): GPS-filtered in terrain (not forced onto trails).",
                        track=tr["track_name"],
                    )
                )
            else:
                snapped_pts, snap_ok, msg = await _snap_respecting_privacy(pts, req.position_mode, anchors, priv_radius_m)
                if snap_ok:
                    any_snapped_ok = True
                msg_params = dict(msg.get("params") or {})
                msg_params["track"] = tr["track_name"]
                messages.append(
                    structured_msg(
                        msg["code"],
                        f"{tr['track_name']}: {msg['message']}",
                        **msg_params,
                    )
                )

        if req.correct_elevation:
            skip_pts = (
                {
                    i
                    for i, p in enumerate(pts)
                    if is_point_in_privacy_zone(float(p["lat"]), float(p["lon"]), anchors, priv_radius_m)
                }
                if privacy_enabled
                else set()
            )
            pts, gain, loss, provider = await correct_track_elevations(pts, skip_indices=skip_pts)
            used_provider = provider
            if snapped_pts:
                skip_snapped = (
                    {
                        i
                        for i, p in enumerate(snapped_pts)
                        if is_point_in_privacy_zone(float(p["lat"]), float(p["lon"]), anchors, priv_radius_m)
                    }
                    if privacy_enabled
                    else set()
                )
                snapped_pts, gain_s, loss_s, provider_s = await correct_track_elevations(
                    snapped_pts, skip_indices=skip_snapped
                )
                if provider_s not in ("raw_smoothed", "none", "privacy_preserved"):
                    used_provider = provider_s
                if idx == 0:
                    primary_gain, primary_loss = gain_s, loss_s
                    primary_ele_provider = used_provider
            elif idx == 0:
                primary_gain, primary_loss = gain, loss
                primary_ele_provider = used_provider
            if used_provider not in ("raw_smoothed", "none", "privacy_preserved"):
                any_ele_ok = True
            messages.append(
                structured_msg(
                    "ELEVATION_CORRECTED",
                    f"{tr['track_name']}: Elevation corrected via {used_provider} (+{gain} m / -{loss} m).",
                    track=tr["track_name"],
                    provider=used_provider,
                    gain=gain,
                    loss=loss,
                )
            )

        track_updates.append((json.dumps(pts), json.dumps(snapped_pts) if snapped_pts else None, tr["id"]))

    new_ele_flag = (1 if any_ele_ok else 0) if req.correct_elevation else act["is_elevation_corrected"]
    if req.position_mode in ("snap_trail", "snap_bicycle", "snap_road"):
        new_snap_flag = 1 if any_snapped_ok else 0
    elif req.position_mode in ("none", "filter"):
        new_snap_flag = 0
    else:
        new_snap_flag = act["is_snapped"]

    replaced_tracks = 0
    with get_conn() as conn:
        for pts_json, snapped_json, tr_id in track_updates:
            cur = conn.execute(
                "UPDATE activity_tracks SET points_json = ?, snapped_points_json = ? WHERE id = ?",
                (pts_json, snapped_json, tr_id),
            )
            if cur.rowcount == 0:
                replaced_tracks += 1
        if replaced_tracks > 0:
            messages.append(
                structured_msg(
                    "TRACK_REPLACED_DURING_CORRECTION",
                    "Track was replaced by a concurrent sync while correcting; please run correction again.",
                    count=replaced_tracks,
                )
            )
        conn.execute(
            """
            UPDATE activities SET
                corrected_gain_m = COALESCE(?, corrected_gain_m),
                corrected_loss_m = COALESCE(?, corrected_loss_m),
                is_elevation_corrected = ?,
                elevation_provider = ?,
                is_snapped = ?
            WHERE id = ?
            """,
            (
                primary_gain,
                primary_loss,
                new_ele_flag,
                primary_ele_provider,
                new_snap_flag,
                activity_id,
            ),
        )

    return {
        "ok": True,
        "messages": messages,
        "corrected_gain_m": primary_gain,
        "corrected_loss_m": primary_loss,
        "is_elevation_corrected": bool(new_ele_flag),
        "elevation_provider": primary_ele_provider,
        "is_snapped": bool(new_snap_flag),
    }


@router.post("/{activity_id}/segment-stats")
def compute_segment_stats(
    activity_id: int,
    req: SegmentStatsRequest,
    apply_privacy: bool | None = Query(default=None),
) -> dict[str, Any]:
    with get_conn() as conn:
        tracks = conn.execute(
            "SELECT points_json, snapped_points_json FROM activity_tracks WHERE activity_id = ? ORDER BY (merged_from_activity_id IS NOT NULL) ASC, id ASC",
            (activity_id,),
        ).fetchall()
        privacy_cfg = _load_privacy_config(conn)
    if not tracks or req.track_index >= len(tracks):
        raise api_error(404, "TRACK_NOT_FOUND", "Track not found.")

    row = tracks[req.track_index]
    pts = json.loads(row["points_json"])
    snapped = json.loads(row["snapped_points_json"]) if row["snapped_points_json"] else None
    eff_apply_privacy = req.apply_privacy if req.apply_privacy is not None else apply_privacy
    pts, snapped, _ = _mask_track_payload(pts, snapped, [], privacy_cfg, eff_apply_privacy, activity_id=activity_id)
    raw_pts = snapped if (req.use_snapped and snapped) else pts
    i0 = max(0, min(req.start_idx, req.end_idx))
    i1 = min(len(raw_pts) - 1, max(req.start_idx, req.end_idx))
    sub = raw_pts[i0 : i1 + 1]
    if len(sub) < 2:
        raise api_error(400, "SEGMENT_MIN_POINTS", "Select at least 2 points in the segment.")

    dist = sum(haversine_m(sub[i - 1]["lat"], sub[i - 1]["lon"], sub[i]["lat"], sub[i]["lon"]) for i in range(1, len(sub)))
    speeds = [p["speed_mps"] for p in sub if p.get("speed_mps") is not None]
    hrs = [p["hr"] for p in sub if p.get("hr") is not None]
    eles = [p.get("ele_corrected") if p.get("ele_corrected") is not None else p.get("ele_raw") for p in sub]
    gain, loss = compute_elevation_stats(eles)

    return {
        "start_idx": i0,
        "end_idx": i1,
        "points_count": len(sub),
        "distance_m": round(dist, 1),
        "elevation_gain_m": gain,
        "elevation_loss_m": loss,
        "avg_speed_mps": round(sum(speeds) / len(speeds), 2) if speeds else 0.0,
        "max_speed_mps": round(max(speeds), 2) if speeds else 0.0,
        "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
        "max_hr": max(hrs) if hrs else None,
    }


@router.delete("/{activity_id}")
def delete_activity(activity_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM activities WHERE id = ?", (activity_id,))
        if cur.rowcount == 0:
            raise api_error(404, "ACTIVITY_NOT_FOUND", "Activity not found.")
    return {"deleted": True}
