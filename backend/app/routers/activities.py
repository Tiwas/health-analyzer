from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, UploadFile

from ..db import get_conn
from ..models import CorrectionRequest, SegmentStatsRequest
from ..services.elevation import correct_track_elevations
from ..services.geo import (
    apply_privacy_mask,
    compute_elevation_stats,
    filter_gps_outliers_and_smooth,
    haversine_m,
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
               start_time, duration_sec, moving_duration_sec, distance_m,
               elevation_gain_m, elevation_loss_m, corrected_gain_m, corrected_loss_m,
               avg_speed_mps, max_speed_mps, avg_hr, max_hr, calories, avg_cadence, avg_power,
               training_effect_aerobic, training_effect_anaerobic,
               has_gps, is_snapped, is_elevation_corrected,
               overlap_group_id, is_duplicate_hidden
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
    apply_privacy: bool = Query(default=False),
) -> dict[str, Any]:
    with get_conn() as conn:
        act = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if not act:
            raise HTTPException(status_code=404, detail="Aktivitet ikke funnet")
        track_rows = conn.execute(
            "SELECT * FROM activity_tracks WHERE activity_id = ? ORDER BY id ASC",
            (activity_id,),
        ).fetchall()
        priv_row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()

    privacy_cfg = json.loads(priv_row["value"]) if priv_row else {}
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
        if apply_privacy and privacy_cfg.get("enabled"):
            r_m = float(privacy_cfg.get("radius_m", 300.0))
            pts = apply_privacy_mask(pts, privacy_cfg.get("home_lat"), privacy_cfg.get("home_lon"), r_m)
            if snapped:
                snapped = apply_privacy_mask(snapped, privacy_cfg.get("home_lat"), privacy_cfg.get("home_lon"), r_m)
        tracks.append({
            "id": tr["id"],
            "track_name": tr["track_name"],
            "track_role": tr["track_role"],
            "color": tr["color"],
            "points": pts,
            "snapped_points": snapped,
            "waypoints": json.loads(tr["waypoints_json"] or "[]"),
            "stats": json.loads(tr["stats_json"] or "{}"),
        })

    return {**summary, "raw_metadata": raw_meta, "tracks": tracks}


@router.post("/upload")
async def upload_activity_file(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Tom fil.")
    try:
        parsed = parse_activity_file(raw, file.filename or "upload.gpx")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Kunne ikke lese filen: {exc}") from exc

    ext_id = f"upload_{uuid.uuid4().hex[:12]}"
    source = "alpha_gpx" if parsed["device_type"] == "alpha" else "manual_upload"

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO activities (
                external_id, source, device_name, device_type, name, activity_type,
                start_time, duration_sec, moving_duration_sec, distance_m,
                elevation_gain_m, elevation_loss_m, avg_speed_mps, max_speed_mps,
                avg_hr, max_hr, calories, avg_cadence, avg_power,
                training_effect_aerobic, training_effect_anaerobic, has_gps, raw_metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ext_id,
                source,
                parsed.get("device_name", ""),
                parsed.get("device_type", "watch"),
                parsed["name"],
                parsed.get("activity_type", "other"),
                parsed["start_time"],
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

    return {"id": act_id, "name": parsed["name"], "tracks_count": len(parsed.get("tracks", [])), "device_type": parsed["device_type"]}


@router.post("/{primary_id}/merge/{secondary_id}")
def merge_overlapping_activity(primary_id: int, secondary_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            return merge_activities_tracks(conn, primary_id, secondary_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{activity_id}/promote")
def promote_overlapping_activity(activity_id: int) -> dict[str, Any]:
    """Manually make this overlapping activity the active visible one in its overlap group."""
    with get_conn() as conn:
        row = conn.execute("SELECT id, overlap_group_id FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Aktivitet ikke funnet")
        if row["overlap_group_id"]:
            conn.execute(
                "UPDATE activities SET is_duplicate_hidden = 1 WHERE overlap_group_id = ?",
                (row["overlap_group_id"],),
            )
        conn.execute("UPDATE activities SET is_duplicate_hidden = 0 WHERE id = ?", (activity_id,))
    return {"promoted": activity_id}


@router.post("/{activity_id}/correct")
async def correct_activity(activity_id: int, req: CorrectionRequest) -> dict[str, Any]:
    with get_conn() as conn:
        act = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if not act:
            raise HTTPException(status_code=404, detail="Aktivitet ikke funnet")
        track_rows = conn.execute(
            "SELECT * FROM activity_tracks WHERE activity_id = ? ORDER BY id ASC",
            (activity_id,),
        ).fetchall()

    messages: list[str] = []
    primary_gain = act["corrected_gain_m"]
    primary_loss = act["corrected_loss_m"]
    any_snapped = False

    for idx, tr in enumerate(track_rows):
        pts = json.loads(tr["points_json"])
        snapped_pts: list[dict[str, Any]] | None = None

        if req.position_mode == "filter":
            snapped_pts = filter_gps_outliers_and_smooth(pts)
            any_snapped = True
            messages.append(f"{tr['track_name']}: GPS-støy filtrert og jevnet ut ({len(snapped_pts)} pkt).")
        elif req.position_mode in ("snap_trail", "snap_bicycle", "snap_road"):
            # Do not force dog tracks onto roads/trails unless primary/handler
            if tr["track_role"] == "dog":
                snapped_pts = filter_gps_outliers_and_smooth(pts)
                any_snapped = True
                messages.append(f"{tr['track_name']} (hund): GPS-filtrert i terreng (ikke tvunget til sti).")
            else:
                snapped_pts, ok, msg = await snap_gps_track_valhalla(pts, mode=req.position_mode)
                if not ok:
                    snapped_pts = filter_gps_outliers_and_smooth(pts)
                any_snapped = True
                messages.append(f"{tr['track_name']}: {msg}")

        if req.correct_elevation:
            pts, gain, loss, provider = await correct_track_elevations(pts)
            if snapped_pts:
                snapped_pts, gain_s, loss_s, _ = await correct_track_elevations(snapped_pts)
                if idx == 0:
                    primary_gain, primary_loss = gain_s, loss_s
            elif idx == 0:
                primary_gain, primary_loss = gain, loss
            messages.append(f"{tr['track_name']}: Høyde korrigert via {provider} (+{gain} m / -{loss} m).")

        with get_conn() as conn:
            conn.execute(
                "UPDATE activity_tracks SET points_json = ?, snapped_points_json = ? WHERE id = ?",
                (json.dumps(pts), json.dumps(snapped_pts) if snapped_pts else None, tr["id"]),
            )

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE activities SET
                corrected_gain_m = COALESCE(?, corrected_gain_m),
                corrected_loss_m = COALESCE(?, corrected_loss_m),
                is_elevation_corrected = ?,
                is_snapped = ?
            WHERE id = ?
            """,
            (
                primary_gain,
                primary_loss,
                1 if req.correct_elevation else act["is_elevation_corrected"],
                1 if any_snapped else (0 if req.position_mode == "none" else act["is_snapped"]),
                activity_id,
            ),
        )

    return {"ok": True, "messages": messages, "corrected_gain_m": primary_gain, "corrected_loss_m": primary_loss}


@router.post("/{activity_id}/segment-stats")
def compute_segment_stats(activity_id: int, req: SegmentStatsRequest) -> dict[str, Any]:
    with get_conn() as conn:
        tracks = conn.execute(
            "SELECT points_json, snapped_points_json FROM activity_tracks WHERE activity_id = ? ORDER BY id ASC",
            (activity_id,),
        ).fetchall()
    if not tracks or req.track_index >= len(tracks):
        raise HTTPException(status_code=404, detail="Spor ikke funnet")

    row = tracks[req.track_index]
    raw_pts = json.loads(row["snapped_points_json"] if (req.use_snapped and row["snapped_points_json"]) else row["points_json"])
    i0 = max(0, min(req.start_idx, req.end_idx))
    i1 = min(len(raw_pts) - 1, max(req.start_idx, req.end_idx))
    sub = raw_pts[i0 : i1 + 1]
    if len(sub) < 2:
        raise HTTPException(status_code=400, detail="Velg minst 2 punkter i segmentet.")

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
            raise HTTPException(status_code=404, detail="Aktivitet ikke funnet")
    return {"deleted": True}
