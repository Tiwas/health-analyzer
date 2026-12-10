from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Query, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from ..db import get_conn
from ..errors import DomainError, api_error, structured_msg
from ..models import ElevationProfileRequest, PlannedRouteIn, SendToGarminRequest, SnapSegmentRequest
from ..services.elevation import fetch_elevations_for_coords
from ..services.garmin_device import (
    GARMIN_CONNECT_COURSES_URL,
    GARMIN_EXPLORE_URL,
    build_gpx_content_disposition,
    discover_garmin_usb_devices,
    is_running_in_docker,
    write_gpx_to_garmin_device,
)
from ..services.geo import (
    compute_elevation_stats,
    haversine_m,
    is_point_in_privacy_zone,
    privacy_anchors,
    resolve_privacy_zone,
    simplify_point_indices_rdp,
)
from ..services.geocoding import geocode_query
from ..services.gpx_export import export_route_to_gpx
from ..services.privacy import load_privacy_context, mask_track_payload
from ..services.routing import route_segment_valhalla
from ..services.sample_data import auto_switch_personal_notice, ensure_personal_mode_on_write, get_data_mode
from ..uploads import parse_activity_file_async, read_upload_bytes

router = APIRouter(prefix="/api/routes", tags=["routes"])


def _load_route_privacy_zone(
    fallback_lon_lat: list[tuple[float, float]] | None = None,
) -> tuple[list[tuple[float, float]], float]:
    cfg, salt = load_privacy_context()
    if not cfg.get("enabled"):
        return [], 0.0
    radius_m = float(cfg["radius_m"])
    salt_str = salt or ""
    home_lat = cfg.get("home_lat")
    home_lon = cfg.get("home_lon")
    if home_lat is not None and home_lon is not None:
        raw_anchors = privacy_anchors([], home_lat, home_lon)
        return resolve_privacy_zone(raw_anchors, radius_m, seed_id="route_planner:home", salt=salt_str)
    if fallback_lon_lat:
        pts = [{"lat": float(lat), "lon": float(lon)} for lon, lat in fallback_lon_lat]
        raw_anchors = privacy_anchors(pts, None, None)
        seed = f"route_planner:{raw_anchors[0][0]:.4f},{raw_anchors[0][1]:.4f}:{raw_anchors[-1][0]:.4f},{raw_anchors[-1][1]:.4f}"
        return resolve_privacy_zone(raw_anchors, radius_m, seed_id=seed, salt=salt_str)
    return [], 0.0


@router.get("/geocode")
async def search_location(q: str = Query(..., min_length=1)) -> list[dict[str, Any]]:
    return await geocode_query(q)


@router.get("/garmin-devices")
async def list_garmin_devices() -> dict[str, Any]:
    """List connected Garmin USB devices ready to receive GPX courses/tracks."""
    in_docker = is_running_in_docker()
    devices = await run_in_threadpool(discover_garmin_usb_devices)
    return {
        "devices": devices,
        "usb_supported": not in_docker,
        "usb_unavailable_reason": "DOCKER_NO_USB" if in_docker else None,
        "garmin_connect_courses_url": GARMIN_CONNECT_COURSES_URL,
        "garmin_explore_url": GARMIN_EXPLORE_URL,
    }


@router.post("/send-to-garmin")
async def send_route_to_garmin(req: SendToGarminRequest) -> dict[str, Any]:
    """Export the planned route as GPX 1.1 directly onto a connected Garmin USB device."""
    if len(req.route.coordinates) < 2:
        raise api_error(400, "ROUTE_NO_POINTS", "Add at least 2 points before sending to Garmin.")
    xml = export_route_to_gpx(
        name=req.route.name or "Planned route",
        coordinates=req.route.coordinates,
        anchors=[a.model_dump() for a in req.route.anchors],
        description=req.route.description or "",
    )
    try:
        return await run_in_threadpool(write_gpx_to_garmin_device, req.target_dir, req.route.name, xml)
    except DomainError as exc:
        raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc
    except ValueError as exc:
        raise api_error(400, "GARMIN_WRITE_FAILED", f"Could not write route to Garmin device: {exc}", reason=str(exc)) from exc
    except OSError as exc:
        raise api_error(500, "GARMIN_WRITE_FAILED", f"Could not write route to Garmin device: {exc}", reason=str(exc)) from exc


@router.get("")
def list_planned_routes() -> list[dict[str, Any]]:
    with get_conn() as conn:
        mode = get_data_mode(conn)
        where = "WHERE COALESCE(is_demo, 0) = 1" if mode == "demo" else "WHERE COALESCE(is_demo, 0) = 0"
        rows = conn.execute(f"SELECT * FROM planned_routes {where} ORDER BY updated_at DESC").fetchall()
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "name": r["name"],
            "description": r["description"],
            "activity_profile": r["activity_profile"],
            "anchors": json.loads(r["anchors_json"]),
            "segments": json.loads(r["segments_json"]),
            "coordinates": json.loads(r["coordinates_json"]),
            "distance_m": r["distance_m"],
            "elevation_gain_m": r["elevation_gain_m"],
            "elevation_loss_m": r["elevation_loss_m"],
            "estimated_duration_sec": r["estimated_duration_sec"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        })
    return out


@router.get("/{route_id}/track")
def get_planned_route_track(
    route_id: int,
    apply_privacy: bool | None = Query(default=None),
) -> dict[str, Any]:
    """Return planned route coordinates with optional privacy-zone masking for 3D comparison."""
    with get_conn() as conn:
        mode = get_data_mode(conn)
        where = "COALESCE(is_demo, 0) = 1" if mode == "demo" else "COALESCE(is_demo, 0) = 0"
        row = conn.execute(
            f"SELECT id, name, coordinates_json FROM planned_routes WHERE id = ? AND {where}",
            (route_id,),
        ).fetchone()
        if not row:
            raise api_error(404, "ROUTE_NOT_FOUND", "Planned route not found.")
        privacy_cfg, privacy_salt = load_privacy_context(conn)

    raw_coords = json.loads(row["coordinates_json"])
    pts = [
        {"lat": float(c[1]), "lon": float(c[0]), "_orig": c}
        for c in raw_coords
        if isinstance(c, (list, tuple)) and len(c) >= 2
    ]
    masked_pts, _, _ = mask_track_payload(
        pts,
        None,
        [],
        privacy_cfg,
        apply_privacy,
        seed_id=f"planned_route:{route_id}",
        privacy_salt=privacy_salt,
    )
    return {
        "id": row["id"],
        "name": row["name"],
        "coordinates": [p["_orig"] for p in masked_pts],
    }


@router.post("")
def create_planned_route(route: PlannedRouteIn) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO planned_routes (
                name, description, activity_profile, anchors_json, segments_json,
                coordinates_json, distance_m, elevation_gain_m, elevation_loss_m,
                estimated_duration_sec, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                route.name,
                route.description,
                route.activity_profile,
                json.dumps([a.model_dump() for a in route.anchors]),
                json.dumps([s.model_dump() for s in route.segments]),
                json.dumps(route.coordinates),
                route.distance_m,
                route.elevation_gain_m,
                route.elevation_loss_m,
                route.estimated_duration_sec,
                now,
                now,
            ),
        )
        route_id = cur.lastrowid
        switched = ensure_personal_mode_on_write(conn)
    warnings = [auto_switch_personal_notice()] if switched else []
    return {"id": route_id, **route.model_dump(), "created_at": now, "updated_at": now, "warnings": warnings}


@router.put("/{route_id}")
def update_planned_route(route_id: int, route: PlannedRouteIn) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT is_demo FROM planned_routes WHERE id = ?",
            (route_id,),
        ).fetchone()
        if not existing:
            raise api_error(404, "ROUTE_NOT_FOUND", "Planned route not found.")
        conn.execute(
            """
            UPDATE planned_routes SET
                name = ?, description = ?, activity_profile = ?, anchors_json = ?,
                segments_json = ?, coordinates_json = ?, distance_m = ?,
                elevation_gain_m = ?, elevation_loss_m = ?, estimated_duration_sec = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                route.name,
                route.description,
                route.activity_profile,
                json.dumps([a.model_dump() for a in route.anchors]),
                json.dumps([s.model_dump() for s in route.segments]),
                json.dumps(route.coordinates),
                route.distance_m,
                route.elevation_gain_m,
                route.elevation_loss_m,
                route.estimated_duration_sec,
                now,
                route_id,
            ),
        )
        switched = False if existing["is_demo"] else ensure_personal_mode_on_write(conn)
    warnings = [auto_switch_personal_notice()] if switched else []
    return {"id": route_id, **route.model_dump(), "updated_at": now, "warnings": warnings}


@router.delete("/{route_id}")
def delete_planned_route(route_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM planned_routes WHERE id = ?", (route_id,))
        if cur.rowcount == 0:
            raise api_error(404, "ROUTE_NOT_FOUND", "Planned route not found.")
    return {"deleted": True}


@router.post("/snap-segment")
async def snap_segment(req: SnapSegmentRequest) -> dict[str, Any]:
    fallback_bounds: list[tuple[float, float]] = []
    if req.route_start is not None:
        fallback_bounds.append((float(req.route_start[0]), float(req.route_start[1])))
    if req.route_end is not None:
        fallback_bounds.append((float(req.route_end[0]), float(req.route_end[1])))
    if not fallback_bounds and req.points:
        fallback_bounds = [(float(req.points[0][0]), float(req.points[0][1])), (float(req.points[-1][0]), float(req.points[-1][1]))]
    anchors, radius_m = _load_route_privacy_zone(fallback_lon_lat=fallback_bounds)
    if anchors and radius_m > 0 and req.points:
        in_flags = [
            is_point_in_privacy_zone(float(p[1]), float(p[0]), anchors, radius_m)
            for p in req.points
        ]
        if any(in_flags):
            # Split into contiguous outside-zone runs; keep any run touching/inside the privacy zone unsnapped.
            runs: list[tuple[bool, list[list[float]]]] = []
            for pt, inside in zip(req.points, in_flags):
                if not runs or runs[-1][0] != inside:
                    runs.append((inside, [pt]))
                else:
                    runs[-1][1].append(pt)

            stitched: list[list[float]] = []
            any_snapped = False
            last_msg: dict[str, Any] | str = structured_msg(
                "SEGMENT_PRIVACY_UNSNAPPED",
                "Privacy zone active – segment kept unsnapped.",
            )
            for inside, chunk in runs:
                if inside or len(chunk) < 2:
                    stitched.extend(chunk)
                else:
                    seg_coords, _, seg_snapped, seg_msg = await route_segment_valhalla(chunk, mode=req.mode)
                    if seg_snapped:
                        any_snapped = True
                    last_msg = seg_msg
                    stitched.extend(seg_coords)

            dist_m = 0.0
            for i in range(1, len(stitched)):
                dist_m += haversine_m(stitched[i - 1][1], stitched[i - 1][0], stitched[i][1], stitched[i][0])
            return {
                "coordinates": stitched,
                "distance_m": round(dist_m, 1),
                "snapped": any_snapped,
                "message": last_msg,
            }

    coords, dist_m, snapped, message = await route_segment_valhalla(req.points, mode=req.mode)
    return {
        "coordinates": coords,
        "distance_m": dist_m,
        "snapped": snapped,
        "message": message,
    }


@router.post("/elevation-profile")
async def get_elevation_profile(req: ElevationProfileRequest) -> dict[str, Any]:
    if len(req.coordinates) < 2:
        return {"coordinates": req.coordinates, "profile": [], "distance_m": 0.0, "elevation_gain_m": 0.0, "elevation_loss_m": 0.0}

    lon_lat = [(float(c[0]), float(c[1])) for c in req.coordinates]
    anchors, radius_m = _load_route_privacy_zone(fallback_lon_lat=lon_lat)
    skip_indices = (
        {
            i
            for i, (lon, lat) in enumerate(lon_lat)
            if is_point_in_privacy_zone(lat, lon, anchors, radius_m)
        }
        if anchors and radius_m > 0
        else set()
    )

    elevs: list[float | None] = [None] * len(lon_lat)
    public_indices = [i for i in range(len(lon_lat)) if i not in skip_indices]
    if public_indices:
        public_coords = [lon_lat[i] for i in public_indices]
        fetched, _ = await fetch_elevations_for_coords(public_coords)
        for pos, orig_idx in enumerate(public_indices):
            elevs[orig_idx] = fetched[pos]

        # Linearly interpolate skipped in-zone points between nearest outside-zone elevations
        for pos in range(len(public_indices) - 1):
            i0, i1 = public_indices[pos], public_indices[pos + 1]
            z0, z1 = elevs[i0], elevs[i1]
            if z0 is not None and z1 is not None and i1 > i0 + 1:
                for idx in range(i0 + 1, i1):
                    t = (idx - i0) / (i1 - i0)
                    elevs[idx] = round(z0 + t * (z1 - z0), 1)

    out_coords: list[list[float]] = []
    profile: list[dict[str, Any]] = []
    cum_dist = 0.0

    for idx, (lon, lat) in enumerate(lon_lat):
        if idx > 0:
            cum_dist += haversine_m(lon_lat[idx - 1][1], lon_lat[idx - 1][0], lat, lon)
        ele = elevs[idx] if elevs[idx] is not None else (float(req.coordinates[idx][2]) if len(req.coordinates[idx]) > 2 else None)
        out_coords.append([lon, lat] + ([ele] if ele is not None else []))
        profile.append({"dist_m": round(cum_dist, 1), "ele": ele, "lon": lon, "lat": lat})

    gain, loss = compute_elevation_stats([p["ele"] for p in profile])
    return {
        "coordinates": out_coords,
        "profile": profile,
        "distance_m": round(cum_dist, 1),
        "elevation_gain_m": gain,
        "elevation_loss_m": loss,
    }


@router.post("/import")
async def import_route_file(
    file: UploadFile = File(...),
    track_index: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Import a GPX, KML, or KMZ file and convert it into editable anchors and segments for the route planner."""
    filename = file.filename or "route.gpx"
    ext = Path(filename).suffix.lower()
    if ext not in {".gpx", ".kml", ".kmz"}:
        raise api_error(
            400,
            "UNSUPPORTED_ROUTE_FORMAT",
            "Unsupported route file format. Use .gpx, .kml, or .kmz.",
            filename=filename,
        )

    raw = await read_upload_bytes(file)
    try:
        parsed = await parse_activity_file_async(raw, filename)
    except DomainError as exc:
        raise api_error(exc.status_code, exc.code, exc.message, **exc.params) from exc
    except Exception as exc:
        raise api_error(400, "FILE_PARSE_FAILED", f"Could not parse file: {exc}", reason=str(exc)) from exc

    tracks = parsed.get("tracks") or []
    if not tracks:
        raise api_error(400, "ROUTE_NO_POINTS", "No track or route points found in the uploaded file.")

    chosen_idx = min(track_index, len(tracks) - 1)
    chosen = tracks[chosen_idx]
    pts = [
        p
        for p in (chosen.get("points") or [])
        if p.get("lat") is not None and p.get("lon") is not None
    ]
    if len(pts) < 2:
        raise api_error(400, "ROUTE_NO_POINTS", "At least 2 valid GPS points are required to import a route.")

    anchor_indices = simplify_point_indices_rdp([(float(p["lon"]), float(p["lat"])) for p in pts], max_anchors=28)

    # Optionally label anchors that match named waypoints inside 60m
    named_wpts = [
        w
        for w in (chosen.get("waypoints") or [])
        if (w.get("name") or "").strip() and (w.get("symbol") or "") != "trackpoint"
    ]

    anchors: list[dict[str, Any]] = []
    for k, pt_idx in enumerate(anchor_indices):
        pt = pts[pt_idx]
        lat = round(float(pt["lat"]), 6)
        lon = round(float(pt["lon"]), 6)
        label = f"WP{k + 1}"
        best_d = 60.0
        for w in named_wpts:
            if w.get("lat") is None or w.get("lon") is None:
                continue
            d = haversine_m(lat, lon, float(w["lat"]), float(w["lon"]))
            if d < best_d:
                best_d = d
                label = str(w["name"]).strip()
        anchors.append({"id": f"anc_{uuid.uuid4().hex[:7]}", "lat": lat, "lon": lon, "label": label})

    def _pt_coord(p: dict[str, Any]) -> list[float]:
        ele = p.get("ele_corrected") if p.get("ele_corrected") is not None else p.get("ele_raw")
        c = [round(float(p["lon"]), 7), round(float(p["lat"]), 7)]
        if ele is not None:
            c.append(round(float(ele), 2))
        return c

    segments: list[dict[str, Any]] = []
    for i in range(len(anchor_indices) - 1):
        i0, i1 = anchor_indices[i], anchor_indices[i + 1]
        seg_pts = pts[i0 : i1 + 1]
        seg_coords = [_pt_coord(p) for p in seg_pts]
        seg_dist = sum(
            haversine_m(seg_coords[j - 1][1], seg_coords[j - 1][0], seg_coords[j][1], seg_coords[j][0])
            for j in range(1, len(seg_coords))
        )
        segments.append({
            "id": f"seg_{uuid.uuid4().hex[:7]}",
            "from_anchor_id": anchors[i]["id"],
            "to_anchor_id": anchors[i + 1]["id"],
            "mode": "freehand",
            "control_point": None,
            "coordinates": seg_coords,
            "distance_m": round(seg_dist, 1),
            "snapped": False,
        })

    all_coords = [_pt_coord(p) for p in pts]
    elev_profile: list[dict[str, Any]] = []
    cum_dist = 0.0
    for idx, c in enumerate(all_coords):
        if idx > 0:
            cum_dist += haversine_m(all_coords[idx - 1][1], all_coords[idx - 1][0], c[1], c[0])
        if len(c) > 2:
            elev_profile.append({"dist_m": round(cum_dist, 1), "ele": c[2], "lon": c[0], "lat": c[1]})

    gain, loss = compute_elevation_stats([p["ele"] for p in elev_profile]) if elev_profile else (0.0, 0.0)
    act_type = str(parsed.get("activity_type") or "").lower()
    if "cycl" in act_type or "bik" in act_type:
        profile = "bicycle"
    elif "driv" in act_type or "road" in act_type:
        profile = "road"
    else:
        profile = "trail"

    speed_mps = 5.2 if profile == "bicycle" else 12.0 if profile == "road" else 1.35
    est_dur = round(cum_dist / speed_mps + gain * 4.5)

    return {
        "name": parsed.get("name") or Path(filename).stem,
        "activity_profile": profile,
        "anchors": anchors,
        "segments": segments,
        "coordinates": all_coords,
        "distance_m": round(cum_dist, 1),
        "elevation_gain_m": gain,
        "elevation_loss_m": loss,
        "estimated_duration_sec": est_dur,
        "elevation_profile": elev_profile if len(elev_profile) > 1 else [],
        "total_points": len(pts),
        "anchor_count": len(anchors),
        "track_names": [str(t.get("track_name") or f"Track {i + 1}") for i, t in enumerate(tracks)],
        "selected_track_index": chosen_idx,
    }


@router.get("/{route_id}/export.gpx")
def export_saved_route_gpx(route_id: int) -> Response:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM planned_routes WHERE id = ?", (route_id,)).fetchone()
    if not row:
        raise api_error(404, "ROUTE_NOT_FOUND", "Planned route not found.")

    xml = export_route_to_gpx(
        name=row["name"],
        coordinates=json.loads(row["coordinates_json"]),
        anchors=json.loads(row["anchors_json"]),
        description=row["description"] or "",
    )
    return Response(
        content=xml,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": build_gpx_content_disposition(row["name"])},
    )


@router.post("/export-preview-gpx")
def export_preview_gpx(route: PlannedRouteIn) -> Response:
    xml = export_route_to_gpx(
        name=route.name or "Planned route",
        coordinates=route.coordinates,
        anchors=[a.model_dump() for a in route.anchors],
        description=route.description or "",
    )
    return Response(
        content=xml,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": build_gpx_content_disposition(route.name or "route")},
    )
