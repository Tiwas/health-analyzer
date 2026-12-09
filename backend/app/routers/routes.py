from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import Response

from ..db import get_conn
from ..errors import api_error
from ..models import ElevationProfileRequest, PlannedRouteIn, SnapSegmentRequest
from ..services.elevation import fetch_elevations_for_coords
from ..services.geo import compute_elevation_stats, haversine_m
from ..services.geocoding import geocode_query
from ..services.gpx_export import export_route_to_gpx
from ..services.routing import route_segment_valhalla

router = APIRouter(prefix="/api/routes", tags=["routes"])


@router.get("/geocode")
async def search_location(q: str = Query(..., min_length=1)) -> list[dict[str, Any]]:
    return await geocode_query(q)


@router.get("")
def list_planned_routes() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM planned_routes ORDER BY updated_at DESC").fetchall()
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
    return {"id": route_id, **route.model_dump(), "created_at": now, "updated_at": now}


@router.put("/{route_id}")
def update_planned_route(route_id: int, route: PlannedRouteIn) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE planned_routes SET
                name = ?, description = ?, activity_profile = ?, anchors_json = ?,
                segments_json = ?, coordinates_json = ?, distance_m = ?,
                elevation_gain_m = ?, elevation_loss_m = ?, estimated_duration_sec = ?, updated_at = ?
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
        if cur.rowcount == 0:
            raise api_error(404, "ROUTE_NOT_FOUND", "Planned route not found.")
    return {"id": route_id, **route.model_dump(), "updated_at": now}


@router.delete("/{route_id}")
def delete_planned_route(route_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM planned_routes WHERE id = ?", (route_id,))
        if cur.rowcount == 0:
            raise api_error(404, "ROUTE_NOT_FOUND", "Planned route not found.")
    return {"deleted": True}


@router.post("/snap-segment")
async def snap_segment(req: SnapSegmentRequest) -> dict[str, Any]:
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
    elevs, _ = await fetch_elevations_for_coords(lon_lat)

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
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in row["name"]).strip("_") or "route"
    return Response(
        content=xml,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.gpx"'},
    )


@router.post("/export-preview-gpx")
def export_preview_gpx(route: PlannedRouteIn) -> Response:
    xml = export_route_to_gpx(
        name=route.name or "Planned route",
        coordinates=route.coordinates,
        anchors=[a.model_dump() for a in route.anchors],
        description=route.description or "",
    )
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in (route.name or "rute")).strip("_") or "rute"
    return Response(
        content=xml,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.gpx"'},
    )
