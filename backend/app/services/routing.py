from __future__ import annotations

import logging
from typing import Any

import httpx

from ..config import settings
from ..errors import structured_msg
from .geo import decode_polyline, downsample_indices, encode_polyline, haversine_m

logger = logging.getLogger(__name__)

COSTING_MAP = {
    "trail": "pedestrian",
    "snap_trail": "pedestrian",
    "pedestrian": "pedestrian",
    "bicycle": "bicycle",
    "snap_bicycle": "bicycle",
    "road": "auto",
    "snap_road": "auto",
}


async def snap_gps_track_valhalla(
    points: list[dict[str, Any]],
    mode: str = "snap_trail",
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    """
    Map-match an existing GPS track to OSM roads/trails via Valhalla /trace_route.
    Preserves timestamps/HR/speed by nearest-point transfer onto the snapped geometry.
    """
    if len(points) < 2:
        return points, False, structured_msg("SNAP_TOO_FEW_POINTS", "Too few points for map-matching.")

    costing = COSTING_MAP.get(mode, "pedestrian")
    sample_idx = downsample_indices(len(points), max_points=250)
    sampled_coords = [(float(points[i]["lon"]), float(points[i]["lat"])) for i in sample_idx]
    encoded = encode_polyline(sampled_coords, precision=6)

    payload = {
        "encoded_polyline": encoded,
        "costing": costing,
        "shape_match": "map_snap",
        "trace_options": {"search_radius": 60, "gps_accuracy": 18},
    }

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(f"{settings.valhalla_base_url.rstrip('/')}/trace_route", json=payload)
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        logger.warning("Valhalla trace_route unavailable (%s): %s", type(exc).__name__, str(exc)[:250])
        return points, False, structured_msg(
            "SNAP_UNAVAILABLE",
            "Snapping unavailable. Showing GPS-filtered track instead.",
            reason=type(exc).__name__,
        )

    legs = (data.get("trip") or {}).get("legs") or []
    snapped_coords: list[tuple[float, float]] = []
    for leg in legs:
        shape = leg.get("shape")
        if shape:
            snapped_coords.extend(decode_polyline(shape, precision=6))

    if len(snapped_coords) < 2:
        return points, False, structured_msg("SNAP_NO_MATCH", "No matching trails or roads found nearby.")

    # Project telemetry (speed, hr, time, raw ele) from nearest original trackpoint
    snapped_points: list[dict[str, Any]] = []
    cum_dist = 0.0
    orig_cursor = 0
    for idx, (lon, lat) in enumerate(snapped_coords):
        if idx > 0:
            prev_lon, prev_lat = snapped_coords[idx - 1]
            cum_dist += haversine_m(prev_lat, prev_lon, lat, lon)

        best_i = orig_cursor
        best_d = float("inf")
        for j in range(max(0, orig_cursor - 5), min(len(points), orig_cursor + 25)):
            d = haversine_m(lat, lon, points[j]["lat"], points[j]["lon"])
            if d < best_d:
                best_d = d
                best_i = j
        orig_cursor = best_i
        ref = points[best_i]

        snapped_points.append({
            "lat": lat,
            "lon": lon,
            "ele_raw": ref.get("ele_raw"),
            "ele_corrected": ref.get("ele_corrected"),
            "time": ref.get("time"),
            "speed_mps": ref.get("speed_mps"),
            "hr": ref.get("hr"),
            "cadence": ref.get("cadence"),
            "power": ref.get("power"),
            "dist_m": round(cum_dist, 2),
            "grade_pct": ref.get("grade_pct"),
        })

    return (
        snapped_points,
        True,
        structured_msg(
            "SNAP_SUCCESS",
            f"Snapped to OSM ({costing}) with {len(snapped_points)} points.",
            costing=costing,
            points=len(snapped_points),
        ),
    )


async def route_segment_valhalla(
    points: list[tuple[float, float]],
    mode: str = "trail",
) -> tuple[list[list[float]], float, bool, dict[str, Any]]:
    """
    Snap a planned route segment between [(lon, lat), ...] along OSM trails/bikeways/roads.
    Falls back gracefully to straight line if Valhalla is unreachable or off-network.
    """
    if len(points) < 2:
        return (
            [[lon, lat] for lon, lat in points],
            0.0,
            False,
            structured_msg("SEGMENT_NEED_TWO_POINTS", "Need at least 2 points."),
        )

    costing = COSTING_MAP.get(mode, "pedestrian")
    body = {
        "locations": [{"lon": lon, "lat": lat} for lon, lat in points],
        "costing": costing,
        "directions_options": {"units": "kilometers"},
    }

    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(f"{settings.valhalla_base_url.rstrip('/')}/route", json=body)
            resp.raise_for_status()
            data = resp.json()
        legs = (data.get("trip") or {}).get("legs") or []
        coords: list[list[float]] = []
        for leg in legs:
            shape = leg.get("shape")
            if shape:
                for lon, lat in decode_polyline(shape, precision=6):
                    coords.append([lon, lat])
        if len(coords) >= 2:
            # Ensure seamless connection when transitioning between off-road anchors and snapped trails
            if haversine_m(points[0][1], points[0][0], coords[0][1], coords[0][0]) > 10.0:
                coords.insert(0, [points[0][0], points[0][1]])
            if haversine_m(points[-1][1], points[-1][0], coords[-1][1], coords[-1][0]) > 10.0:
                coords.append([points[-1][0], points[-1][1]])
            dist_m = sum(
                haversine_m(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0])
                for i in range(1, len(coords))
            )
            return coords, round(dist_m, 1), True, structured_msg("SEGMENT_SNAPPED", f"Snapped to {mode}.", mode=mode)
    except Exception as exc:
        logger.debug("Valhalla /route fallback to straight line: %s", exc)

    # Straight-line fallback
    total_d = sum(
        haversine_m(points[i - 1][1], points[i - 1][0], points[i][1], points[i][0])
        for i in range(1, len(points))
    )
    return (
        [[lon, lat] for lon, lat in points],
        round(total_d, 1),
        False,
        structured_msg("SEGMENT_FREEHAND_FALLBACK", "Freehand fallback (no matching route found or offline)."),
    )
