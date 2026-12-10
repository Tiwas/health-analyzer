from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from ..config import settings
from .geo import compute_elevation_stats, downsample_indices, haversine_m

logger = logging.getLogger(__name__)


def _is_in_norway(lat: float, lon: float) -> bool:
    return 57.5 <= lat <= 71.5 and 4.0 <= lon <= 31.5


async def fetch_elevations_for_coords(coords: list[tuple[float, float]]) -> tuple[list[float | None], str]:
    """
    Fetch terrain elevations (meters) for [(lon, lat), ...].
    Uses Kartverket Høydedata GET API inside Norway and OpenTopoData elsewhere.
    Returns (elevations, actual_provider_used).
    """
    if not coords:
        return [], "none"

    sample_idx = downsample_indices(len(coords), max_points=120)
    sampled = [coords[i] for i in sample_idx]
    sampled_elevations: list[float | None] = [None] * len(sampled)

    center_lon, center_lat = sampled[len(sampled) // 2]
    in_norway = _is_in_norway(center_lat, center_lon)
    used_kartverket = False
    used_opentopo = False

    async with httpx.AsyncClient(timeout=15.0) as client:
        if in_norway:
            try:
                for start in range(0, len(sampled), 50):
                    chunk = sampled[start : start + 50]
                    pts_param = json.dumps(
                        [[round(lon, 6), round(lat, 6)] for lon, lat in chunk],
                        separators=(",", ":"),
                    )
                    resp = await client.get(
                        settings.kartverket_elevation_url,
                        params={"punkter": pts_param, "koordsys": 4326},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    pts = payload.get("punkter", []) if isinstance(payload, dict) else []
                    for j, item in enumerate(pts):
                        if start + j < len(sampled_elevations) and item.get("z") is not None:
                            sampled_elevations[start + j] = round(float(item["z"]), 1)
                            used_kartverket = True
            except Exception as exc:
                logger.warning("Kartverket Høydedata feilet, prøver OpenTopoData fallback: %s", exc)

        # Fallback for missing values or non-Norwegian coordinates
        if any(e is None for e in sampled_elevations):
            try:
                for start in range(0, len(sampled), 80):
                    chunk = sampled[start : start + 80]
                    loc_str = "|".join(f"{lat},{lon}" for lon, lat in chunk)
                    resp = await client.get(settings.opentopodata_url, params={"locations": loc_str})
                    resp.raise_for_status()
                    results = resp.json().get("results", [])
                    for j, item in enumerate(results):
                        if start + j < len(sampled_elevations) and sampled_elevations[start + j] is None:
                            if item.get("elevation") is not None:
                                sampled_elevations[start + j] = round(float(item["elevation"]), 1)
                                used_opentopo = True
            except Exception as exc:
                logger.warning("OpenTopoData fallback feilet: %s", exc)

    # Interpolate sampled elevations back onto all original points
    result: list[float | None] = [None] * len(coords)
    for k, orig_i in enumerate(sample_idx):
        result[orig_i] = sampled_elevations[k]

    for k in range(len(sample_idx) - 1):
        i0, i1 = sample_idx[k], sample_idx[k + 1]
        z0, z1 = result[i0], result[i1]
        if z0 is not None and z1 is not None and i1 > i0 + 1:
            for idx in range(i0 + 1, i1):
                t = (idx - i0) / (i1 - i0)
                result[idx] = round(z0 + t * (z1 - z0), 1)

    if used_kartverket and used_opentopo:
        provider = "kartverket+opentopodata"
    elif used_kartverket:
        provider = "kartverket"
    elif used_opentopo:
        provider = "opentopodata"
    else:
        provider = "raw_smoothed"
    return result, provider


async def correct_track_elevations(
    points: list[dict[str, Any]],
    skip_indices: set[int] | None = None,
) -> tuple[list[dict[str, Any]], float, float, str]:
    """
    Populate `ele_corrected` and recalculate `grade_pct` + elevation gain/loss.
    Points at `skip_indices` (e.g. inside the privacy zone) keep raw elevations and are never sent to external APIs.
    Returns (updated_points, corrected_gain, corrected_loss, provider_used).
    """
    if not points:
        return points, 0.0, 0.0, "none"

    skipped = skip_indices or set()
    public_indices = [i for i in range(len(points)) if i not in skipped]
    if not public_indices:
        for p in points:
            p["ele_corrected"] = p.get("ele_raw")
        for i in range(1, len(points)):
            d = haversine_m(points[i - 1]["lat"], points[i - 1]["lon"], points[i]["lat"], points[i]["lon"])
            e0 = points[i - 1].get("ele_corrected")
            e1 = points[i].get("ele_corrected")
            if d > 2.0 and e0 is not None and e1 is not None:
                points[i]["grade_pct"] = round(((e1 - e0) / d) * 100.0, 1)
        gain, loss = compute_elevation_stats([p.get("ele_corrected") for p in points])
        return points, gain, loss, "privacy_preserved"

    coords = [(float(points[i]["lon"]), float(points[i]["lat"])) for i in public_indices]
    fetched = await fetch_elevations_for_coords(coords)
    if isinstance(fetched, tuple):
        elevs_public, provider = fetched
    else:
        elevs_public = fetched
        provider = "kartverket" if _is_in_norway(coords[0][1], coords[0][0]) else "opentopodata"

    resolved_count = sum(1 for e in elevs_public if e is not None)
    if resolved_count == 0:
        # Offline / API unreachable fallback: smooth raw elevations cleanly (still keeping private indices raw)
        provider = "raw_smoothed"
        raw_vals = [p.get("ele_raw") for p in points]
        for i, p in enumerate(points):
            if i in skipped:
                p["ele_corrected"] = p.get("ele_raw")
            else:
                window = [
                    raw_vals[j]
                    for j in range(max(0, i - 2), min(len(points), i + 3))
                    if j not in skipped and raw_vals[j] is not None
                ]
                p["ele_corrected"] = round(sum(window) / len(window), 1) if window else p.get("ele_raw")
    else:
        for i, p in enumerate(points):
            p["ele_corrected"] = p.get("ele_raw")
        for k, orig_i in enumerate(public_indices):
            if elevs_public[k] is not None:
                points[orig_i]["ele_corrected"] = elevs_public[k]

    for i in range(1, len(points)):
        d = haversine_m(points[i - 1]["lat"], points[i - 1]["lon"], points[i]["lat"], points[i]["lon"])
        e0 = points[i - 1].get("ele_corrected")
        e1 = points[i].get("ele_corrected")
        if d > 2.0 and e0 is not None and e1 is not None:
            points[i]["grade_pct"] = round(((e1 - e0) / d) * 100.0, 1)

    gain, loss = compute_elevation_stats([p.get("ele_corrected") for p in points])
    return points, gain, loss, provider
