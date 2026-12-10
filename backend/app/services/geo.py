from __future__ import annotations

import hashlib
import hmac
import math
from datetime import datetime
from typing import Any


EARTH_RADIUS_M = 6_371_000.0


def optional_float(val: Any) -> float | None:
    """Convert non-None values to float while preserving None as missing data."""
    return float(val) if val is not None else None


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


def _hmac_unit_float(salt: str, label: str) -> float:
    if not salt:
        raise ValueError("Privacy zone salt must not be empty.")
    digest = hmac.new(salt.encode("utf-8"), label.encode("utf-8"), hashlib.sha256).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


# The secret centre shift d lies in [MIN, MAX] * r, so d <= r/2.
PRIVACY_SHIFT_MIN_FRACTION = 0.15
PRIVACY_SHIFT_MAX_FRACTION = 0.35


def shift_privacy_anchor(
    lat: float,
    lon: float,
    radius_m: float,
    salt: str,
) -> tuple[tuple[float, float], float]:
    """Deterministically shift an anchor by secret d in [0.15*r, 0.35*r] (<= r/2) in a secret direction."""
    if not salt:
        raise ValueError("Privacy zone salt must not be empty.")
    if radius_m <= 0:
        return (lat, lon), 0.0
    # The radius is part of the key: with a direction shared across radii, the centres for two
    # radii would lie on one line through home, and home could be solved from them.
    key_prefix = f"center:{lat:.5f},{lon:.5f}:r={radius_m:.2f}"
    u_dist = _hmac_unit_float(salt, f"{key_prefix}:dist")
    u_angle = _hmac_unit_float(salt, f"{key_prefix}:angle")
    span = PRIVACY_SHIFT_MAX_FRACTION - PRIVACY_SHIFT_MIN_FRACTION
    offset_m = (PRIVACY_SHIFT_MIN_FRACTION + span * u_dist) * radius_m
    theta = u_angle * 2.0 * math.pi
    d_lat = (offset_m * math.cos(theta)) / 111_320.0
    cos_lat = max(0.05, math.cos(math.radians(lat)))
    d_lon = (offset_m * math.sin(theta)) / (111_320.0 * cos_lat)
    shifted_lat = max(-90.0, min(90.0, lat + d_lat))
    shifted_lon = ((lon + d_lon + 180.0) % 360.0) - 180.0
    return (round(shifted_lat, 7), round(shifted_lon, 7)), offset_m


def effective_privacy_radius(
    radius_m: float,
    seed_id: int | str,
    salt: str,
    min_offset_m: float = 0.0,
) -> float:
    """Return a deterministic HMAC-salted radius >= radius_m + min_offset_m so cutoffs cannot be predicted."""
    if not salt:
        raise ValueError("Privacy zone salt must not be empty.")
    if radius_m <= 0:
        return radius_m
    frac = _hmac_unit_float(salt, f"privacy_zone:{seed_id}")
    return round(radius_m + min_offset_m + frac * (radius_m * 0.35), 2)


def resolve_privacy_zone(
    anchors: list[tuple[float, float]],
    radius_m: float,
    *,
    seed_id: int | str,
    salt: str,
) -> tuple[list[tuple[float, float]], float]:
    """Shift privacy anchors secretly and return an effective radius guaranteeing full base-radius coverage."""
    if not salt:
        raise ValueError("Privacy zone salt must not be empty.")
    if radius_m <= 0 or not anchors:
        return anchors, 0.0
    shifted: list[tuple[float, float]] = []
    any_shifted = False
    for a_lat, a_lon in anchors:
        pt, d = shift_privacy_anchor(a_lat, a_lon, radius_m, salt)
        shifted.append(pt)
        any_shifted = any_shifted or d > 0
    # Pad by the largest possible shift, not the actual one: with r + d as the floor, the smallest
    # radius seen over many activities converges on r + d and gives the secret shift away.
    min_offset_m = PRIVACY_SHIFT_MAX_FRACTION * radius_m if any_shifted else 0.0
    eff_r = effective_privacy_radius(radius_m, seed_id=seed_id, salt=salt, min_offset_m=min_offset_m)
    return shifted, eff_r


def rezero_track_distances(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-zero dist_m starting at 0.0 on the first visible point so masked prefix length is not leaked."""
    if not points:
        return []
    out = [dict(p) for p in points]
    first_raw = out[0].get("dist_m")
    base = float(first_raw) if first_raw is not None else 0.0
    out[0]["dist_m"] = 0.0
    cum_dist = 0.0
    for i in range(1, len(out)):
        raw_d = out[i].get("dist_m")
        if raw_d is not None and float(raw_d) >= base and (first_raw is not None):
            cum_dist = round(float(raw_d) - base, 2)
        else:
            cum_dist = round(
                cum_dist + haversine_m(out[i - 1]["lat"], out[i - 1]["lon"], out[i]["lat"], out[i]["lon"]),
                2,
            )
        out[i]["dist_m"] = cum_dist
    return out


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


def simplify_point_indices_rdp(coords: list[tuple[float, float]], max_anchors: int = 28) -> list[int]:
    """Select key shape-preserving vertex indices from [(lon, lat), ...] using adaptive Ramer-Douglas-Peucker."""
    n = len(coords)
    if n <= max(2, max_anchors):
        return list(range(n))

    mid_lat_rad = math.radians(sum(c[1] for c in coords) / n)
    m_per_lat = 111_320.0
    m_per_lon = max(1000.0, 111_320.0 * math.cos(mid_lat_rad))
    xy = [(c[0] * m_per_lon, c[1] * m_per_lat) for c in coords]

    def _perp_dist(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        dx = b[0] - a[0]
        dy = b[1] - a[1]
        len_sq = dx * dx + dy * dy
        if len_sq == 0.0:
            return math.hypot(p[0] - a[0], p[1] - a[1])
        t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len_sq
        t = max(0.0, min(1.0, t))
        proj_x = a[0] + t * dx
        proj_y = a[1] + t * dy
        return math.hypot(p[0] - proj_x, p[1] - proj_y)

    def _rdp(tol_m: float) -> list[int]:
        keep = {0, n - 1}
        stack = [(0, n - 1)]
        while stack:
            start, end = stack.pop()
            if end - start < 2:
                continue
            a, b = xy[start], xy[end]
            best_idx = -1
            best_d = -1.0
            for idx in range(start + 1, end):
                d = _perp_dist(xy[idx], a, b)
                if d > best_d:
                    best_d = d
                    best_idx = idx
            if best_d >= tol_m and best_idx != -1:
                keep.add(best_idx)
                stack.append((start, best_idx))
                stack.append((best_idx, end))
        return sorted(keep)

    tol = 15.0
    indices = _rdp(tol)
    while len(indices) > max_anchors and tol < 50_000.0:
        tol *= 1.5
        indices = _rdp(tol)

    if len(indices) > max_anchors:
        interior_pick = downsample_indices(len(indices) - 2, max_anchors - 2)
        indices = [indices[0]] + [indices[1 + i] for i in interior_pick] + [indices[-1]]

    return indices
