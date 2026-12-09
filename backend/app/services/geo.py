from __future__ import annotations

import math
from datetime import datetime
from typing import Any


EARTH_RADIUS_M = 6_371_000.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_elevation_stats(elevations: list[float | None], threshold_m: float = 2.0) -> tuple[float, float]:
    """Compute cumulative ascent/descent using a hysteresis threshold to suppress GPS vertical noise."""
    valid = [e for e in elevations if e is not None]
    if len(valid) < 2:
        return 0.0, 0.0
    gain = 0.0
    loss = 0.0
    ref = valid[0]
    for ele in valid[1:]:
        diff = ele - ref
        if diff >= threshold_m:
            gain += diff
            ref = ele
        elif diff <= -threshold_m:
            loss += -diff
            ref = ele
    return round(gain, 1), round(loss, 1)


def smooth_speeds(points: list[dict[str, Any]], window: int = 3) -> None:
    speeds = [p.get("speed_mps") for p in points]
    n = len(points)
    if n < 3:
        return
    half = window // 2
    for i in range(n):
        vals = [speeds[j] for j in range(max(0, i - half), min(n, i + half + 1)) if speeds[j] is not None]
        if vals:
            points[i]["speed_mps"] = round(sum(vals) / len(vals), 3)


def filter_gps_outliers_and_smooth(points: list[dict[str, Any]], max_jump_mps: float = 28.0) -> list[dict[str, Any]]:
    """Remove unrealistic GPS jumps and apply gentle 3-point weighted smoothing (ideal for off-trail / Alpha dog tracks)."""
    if len(points) < 3:
        return [dict(p) for p in points]

    cleaned: list[dict[str, Any]] = [dict(points[0])]
    for i in range(1, len(points)):
        prev = cleaned[-1]
        cur = dict(points[i])
        dist = haversine_m(prev["lat"], prev["lon"], cur["lat"], cur["lon"])
        if prev.get("time") and cur.get("time"):
            try:
                dt = (datetime.fromisoformat(cur["time"]) - datetime.fromisoformat(prev["time"])).total_seconds()
                if dt > 0 and (dist / dt) > max_jump_mps:
                    continue
            except ValueError:
                pass
        elif dist > 250.0 and i < len(points) - 1:
            # No timestamps: reject obvious single-point teleport spikes
            nxt = points[i + 1]
            span = haversine_m(prev["lat"], prev["lon"], nxt["lat"], nxt["lon"])
            if span < dist * 0.4:
                continue
        cleaned.append(cur)

    if len(cleaned) < 3:
        return cleaned

    smoothed: list[dict[str, Any]] = [dict(cleaned[0])]
    cum_dist = 0.0
    for i in range(1, len(cleaned) - 1):
        p0, p1, p2 = cleaned[i - 1], cleaned[i], cleaned[i + 1]
        pt = dict(p1)
        pt["lat"] = round(0.2 * p0["lat"] + 0.6 * p1["lat"] + 0.2 * p2["lat"], 7)
        pt["lon"] = round(0.2 * p0["lon"] + 0.6 * p1["lon"] + 0.2 * p2["lon"], 7)
        cum_dist += haversine_m(smoothed[-1]["lat"], smoothed[-1]["lon"], pt["lat"], pt["lon"])
        pt["dist_m"] = round(cum_dist, 2)
        smoothed.append(pt)

    last = dict(cleaned[-1])
    cum_dist += haversine_m(smoothed[-1]["lat"], smoothed[-1]["lon"], last["lat"], last["lon"])
    last["dist_m"] = round(cum_dist, 2)
    smoothed.append(last)
    return smoothed


def privacy_anchors(
    points: list[dict[str, Any]],
    home_lat: float | None,
    home_lon: float | None,
) -> list[tuple[float, float]]:
    """Return coordinate centers used to evaluate whether items fall inside the privacy zone."""
    if home_lat is not None and home_lon is not None:
        return [(float(home_lat), float(home_lon))]
    if not points:
        return []
    return [
        (float(points[0]["lat"]), float(points[0]["lon"])),
        (float(points[-1]["lat"]), float(points[-1]["lon"])),
    ]


def is_point_in_privacy_zone(
    lat: float,
    lon: float,
    anchors: list[tuple[float, float]],
    radius_m: float,
) -> bool:
    """Return True when (lat, lon) lies within radius_m of any privacy anchor."""
    if radius_m <= 0 or not anchors:
        return False
    return any(haversine_m(lat, lon, a_lat, a_lon) <= radius_m for a_lat, a_lon in anchors)


def apply_privacy_mask(
    points: list[dict[str, Any]],
    home_lat: float | None,
    home_lon: float | None,
    radius_m: float,
    anchors: list[tuple[float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Hide track points or waypoints within radius_m of a home coordinate (or start/end if home not specified)."""
    if not points or radius_m <= 0:
        return points
    resolved_anchors = anchors if anchors is not None else privacy_anchors(points, home_lat, home_lon)
    if not resolved_anchors:
        return points
    return [
        p
        for p in points
        if not is_point_in_privacy_zone(float(p["lat"]), float(p["lon"]), resolved_anchors, radius_m)
    ]


def decode_polyline(encoded: str, precision: int = 6) -> list[tuple[float, float]]:
    """Decode a Google/Valhalla polyline string into [(lon, lat), ...]."""
    factor = 10**precision
    index = 0
    lat = 0
    lon = 0
    coords: list[tuple[float, float]] = []
    length = len(encoded)

    while index < length:
        for is_lon in (False, True):
            shift = 0
            result = 0
            while True:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += delta
            else:
                lat += delta
        coords.append((round(lon / factor, 7), round(lat / factor, 7)))
    return coords


def encode_polyline(coords: list[tuple[float, float]], precision: int = 6) -> str:
    """Encode [(lon, lat), ...] into polyline format (default precision 6 for Valhalla)."""
    factor = 10**precision
    output: list[str] = []
    prev_lat = 0
    prev_lon = 0

    def _encode_val(v: int) -> None:
        v = ~(v << 1) if v < 0 else (v << 1)
        while v >= 0x20:
            output.append(chr((0x20 | (v & 0x1F)) + 63))
            v >>= 5
        output.append(chr(v + 63))

    for lon, lat in coords:
        ilat = round(lat * factor)
        ilon = round(lon * factor)
        _encode_val(ilat - prev_lat)
        _encode_val(ilon - prev_lon)
        prev_lat, prev_lon = ilat, ilon
    return "".join(output)


def downsample_indices(n: int, max_points: int) -> list[int]:
    if n <= max_points:
        return list(range(n))
    step = (n - 1) / (max_points - 1)
    indices = sorted({round(i * step) for i in range(max_points)})
    if indices[-1] != n - 1:
        indices.append(n - 1)
    return indices
