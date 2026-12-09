from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from starlette.concurrency import run_in_threadpool

from .. import config
from ..db import get_conn
from ..errors import api_error
from ..models import CorrectionRequest, SegmentStatsRequest
from ..services.elevation import correct_track_elevations
from ..services.geo import (
    apply_privacy_mask,
    compute_elevation_stats,
    filter_gps_outliers_and_smooth,
    haversine_m,
    is_point_in_privacy_zone,
    privacy_anchors,
)
from ..services.parsers import parse_activity_file
from ..services.priority import detect_and_resolve_overlaps, merge_activities_tracks
from ..services.routing import snap_gps_track_valhalla

router = APIRouter(prefix="/api/activities", tags=["activities"])


def _row_to_summary(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["has_gps"] = bool(d.get("has_gps"))
    d["is_snapped"] = bool(d.get("is_snapped"))
    d["is_elevation_corrected"] = bool(d.get("is_elevation_corrected"))
    d["start_time_estimated"] = bool(d.get("start_time_estimated"))
    d["is_duplicate_hidden"] = bool(d.get("is_duplicate_hidden"))
    return d


@router.get("")
def list_activities(
    device_type: str | None = Query(default=None),
    activity_type: str | None = Query(default=None),
    search: str | None = Query(default=None),
    include_duplicates: bool = Query(default=False),
    limit: int = Query(default=500, ge=1, le=2000),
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

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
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
        LIMIT ?
    """
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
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
            "SELECT * FROM activity_tracks WHERE activity_id = ? ORDER BY id ASC",
            (activity_id,),
        ).fetchall()
        priv_row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()

    privacy_cfg = json.loads(priv_row["value"]) if priv_row else {}
    privacy_enabled = bool(privacy_cfg.get("enabled"))
    should_mask = privacy_enabled and (apply_privacy is not False)
    summary = _row_to_summary(act)
    raw_meta = {}
    try:
        raw_meta = json.loads(summary.pop("raw_metadata_json", "{}") or "{}")
    except Exception:
        pass

    tracks = []
    for tr in track_rows:
        pts = json.loads(tr["points_json"])
        snapped = json.loads(tr["snapped_points_json"]) if tr["snapped_points_json"] else None
        wpts = json.loads(tr["waypoints_json"] or "[]")
        if should_mask:
            r_m = float(privacy_cfg.get("radius_m", 300.0))
            home_lat = privacy_cfg.get("home_lat")
            home_lon = privacy_cfg.get("home_lon")
            anchors = privacy_anchors(pts, home_lat, home_lon)
            pts = apply_privacy_mask(pts, home_lat, home_lon, r_m, anchors=anchors)
            if snapped:
                snapped = apply_privacy_mask(snapped, home_lat, home_lon, r_m, anchors=anchors)
            wpts = apply_privacy_mask(wpts, home_lat, home_lon, r_m, anchors=anchors)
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
    max_upload_mb = config.settings.max_upload_mb
    max_bytes = max(1, max_upload_mb) * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise api_error(
                413,
                "FILE_TOO_LARGE",
                f"File exceeds maximum allowed size ({max_upload_mb} MB).",
                max_mb=max_upload_mb,
            )
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        raise api_error(400, "EMPTY_FILE", "Empty file.")
    try:
        parsed = await run_in_threadpool(parse_activity_file, raw, file.filename or "upload.gpx")
    except Exception as exc:
        raise api_error(400, "FILE_PARSE_FAILED", f"Could not parse file: {exc}", reason=str(exc)) from exc

    ext_id = f"upload_{uuid.uuid4().hex[:12]}"
    source = "alpha_gpx" if parsed["device_type"] == "alpha" else "manual_upload"
    start_estimated = bool(parsed.get("start_time_estimated"))
    warnings = (
        [f"{parsed['name']}: Mangler starttid i filen – estimert tidspunkt brukt."]
        if start_estimated
        else []
    )

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO activities (
                external_id, source, device_name, device_type, name, activity_type,
                start_time, start_time_estimated, duration_sec, moving_duration_sec, distance_m,
                elevation_gain_m, elevation_loss_m, avg_speed_mps, max_speed_mps,
                avg_hr, max_hr, calories, avg_cadence, avg_power,
                training_effect_aerobic, training_effect_anaerobic, has_gps, raw_metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ext_id,
                source,
                parsed.get("device_name", ""),
                parsed.get("device_type", "watch"),
                parsed["name"],
                parsed.get("activity_type", "other"),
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
                parsed.get("calories"),
                parsed.get("avg_cadence"),
                parsed.get("avg_power"),
                parsed.get("training_effect_aerobic"),
                parsed.get("training_effect_anaerobic"),
                1 if parsed.get("has_gps") else 0,
                json.dumps(parsed.get("raw_metadata", {})),
            ),
        )
        act_id = cur.lastrowid
        for trk in parsed.get("tracks", []):
            conn.execute(
                """
                INSERT INTO activity_tracks (
                    activity_id, track_name, track_role, color, points_json, waypoints_json, stats_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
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
        detect_and_resolve_overlaps(conn)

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
        except ValueError as exc:
            raise api_error(400, "SELF_MERGE_NOT_ALLOWED", str(exc), reason=str(exc)) from exc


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
) -> tuple[list[dict[str, Any]], bool, str]:
    """Snap track segments outside the privacy zone via Valhalla, leaving in-zone points raw."""
    if not anchors or radius_m <= 0:
        snapped, ok, msg = await snap_gps_track_valhalla(pts, mode=mode)
        if not ok:
            snapped = filter_gps_outliers_and_smooth(pts)
        return snapped, ok, msg

    runs: list[tuple[bool, list[dict[str, Any]]]] = []
    for p in pts:
        in_priv = is_point_in_privacy_zone(float(p["lat"]), float(p["lon"]), anchors, radius_m)
        if not runs or runs[-1][0] != in_priv:
            runs.append((in_priv, [p]))
        else:
            runs[-1][1].append(p)

    stitched: list[dict[str, Any]] = []
    msgs: list[str] = []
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
            msgs.append(msg)

    cum_dist = 0.0
    for i, p in enumerate(stitched):
        if i > 0:
            cum_dist += haversine_m(stitched[i - 1]["lat"], stitched[i - 1]["lon"], p["lat"], p["lon"])
        p["dist_m"] = round(cum_dist, 2)

    return stitched, any_ok, (msgs[-1] if msgs else "Ingen punkter utenfor personvernsone å snappe.")


@router.post("/{activity_id}/correct")
async def correct_activity(activity_id: int, req: CorrectionRequest) -> dict[str, Any]:
    with get_conn() as conn:
        act = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if not act:
            raise api_error(404, "ACTIVITY_NOT_FOUND", "Activity not found.")
        track_rows = conn.execute(
            "SELECT * FROM activity_tracks WHERE activity_id = ? ORDER BY id ASC",
            (activity_id,),
        ).fetchall()
        priv_row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()

    privacy_cfg = json.loads(priv_row["value"]) if priv_row else {}
    privacy_enabled = bool(privacy_cfg.get("enabled"))
    priv_radius_m = float(privacy_cfg.get("radius_m", 300.0))
    priv_home_lat = privacy_cfg.get("home_lat")
    priv_home_lon = privacy_cfg.get("home_lon")

    messages: list[str] = []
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
            messages.append(f"{tr['track_name']}: GPS-støy filtrert og jevnet ut ({len(snapped_pts)} pkt).")
        elif req.position_mode in ("snap_trail", "snap_bicycle", "snap_road"):
            # Do not force dog tracks onto roads/trails unless primary/handler
            if tr["track_role"] == "dog":
                snapped_pts = filter_gps_outliers_and_smooth(pts)
                messages.append(f"{tr['track_name']} (hund): GPS-filtrert i terreng (ikke tvunget til sti).")
            else:
                snapped_pts, snap_ok, msg = await _snap_respecting_privacy(pts, req.position_mode, anchors, priv_radius_m)
                if snap_ok:
                    any_snapped_ok = True
                messages.append(f"{tr['track_name']}: {msg}")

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
            messages.append(f"{tr['track_name']}: Høyde korrigert via {used_provider} (+{gain} m / -{loss} m).")

        track_updates.append((json.dumps(pts), json.dumps(snapped_pts) if snapped_pts else None, tr["id"]))

    new_ele_flag = (1 if any_ele_ok else 0) if req.correct_elevation else act["is_elevation_corrected"]
    if req.position_mode in ("snap_trail", "snap_bicycle", "snap_road"):
        new_snap_flag = 1 if any_snapped_ok else 0
    elif req.position_mode in ("none", "filter"):
        new_snap_flag = 0
    else:
        new_snap_flag = act["is_snapped"]

    with get_conn() as conn:
        for pts_json, snapped_json, tr_id in track_updates:
            conn.execute(
                "UPDATE activity_tracks SET points_json = ?, snapped_points_json = ? WHERE id = ?",
                (pts_json, snapped_json, tr_id),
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
def compute_segment_stats(activity_id: int, req: SegmentStatsRequest) -> dict[str, Any]:
    with get_conn() as conn:
        tracks = conn.execute(
            "SELECT points_json, snapped_points_json FROM activity_tracks WHERE activity_id = ? ORDER BY id ASC",
            (activity_id,),
        ).fetchall()
    if not tracks or req.track_index >= len(tracks):
        raise api_error(404, "TRACK_NOT_FOUND", "Track not found.")

    row = tracks[req.track_index]
    raw_pts = json.loads(row["snapped_points_json"] if (req.use_snapped and row["snapped_points_json"]) else row["points_json"])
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
