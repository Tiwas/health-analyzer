from __future__ import annotations

import io
import logging
import math
import re
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import defusedxml.ElementTree as ET

import fitdecode
import gpxpy

from .. import config
from .geo import haversine_m, compute_elevation_stats, smooth_speeds

logger = logging.getLogger(__name__)


SEMICIRCLE_TO_DEG = 180.0 / (2**31)

TRACK_PALETTE = [
    "#22c55e",  # Primary / handler (green)
    "#f97316",  # Dog 1 (orange)
    "#38bdf8",  # Dog 2 (sky blue)
    "#e879f9",  # Dog 3 (magenta)
    "#facc15",  # Extra (yellow)
]


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _detect_device_type(device_name: str, track_roles: list[str], name: str = "") -> str:
    lowered = f"{device_name} {name}".lower()
    if any(k in lowered for k in ("alpha", "astro", "t5", "tt15", "t20", "tt25", "dog", "hund", "jakt")):
        return "alpha"
    if "dog" in track_roles:
        return "alpha"
    if any(k in lowered for k in ("gpsmap", "montana", "etrex", "inreach")):
        return "handheld"
    return "watch"


_BASE_DOG_KEYWORDS = ("dog", "hund", "t5", "tt15", "t20", "tt25", "collar", "halsbånd")
_HANDLER_KEYWORDS = ("handler", "fører", "hunter", "jeger", "alpha", "me", "egen")


def _has_word(text: str, keywords: tuple[str, ...] | list[str]) -> bool:
    if not keywords:
        return False
    pattern = r"(?<!\w)(?:" + "|".join(re.escape(k) for k in keywords) + r")(?!\w)"
    return bool(re.search(pattern, text))


def _detect_track_role(track_name: str, index: int) -> str:
    lowered = track_name.lower()
    dog_keywords = list(_BASE_DOG_KEYWORDS) + list(config.settings.alpha_dog_name_list)
    if _has_word(lowered, dog_keywords):
        return "dog"
    if _has_word(lowered, _HANDLER_KEYWORDS):
        return "handler"
    return "primary" if index == 0 else "dog"


def _enrich_points(points: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not points:
        return [], {"distance_m": 0.0, "elevation_gain_m": 0.0, "elevation_loss_m": 0.0, "avg_speed_mps": 0.0, "max_speed_mps": 0.0}

    cum_dist = 0.0
    prev_t: datetime | None = None
    moving_time = 0.0
    total_time = 0.0
    hrs: list[int] = []
    cadences: list[float] = []
    powers: list[float] = []

    for i, pt in enumerate(points):
        t_cur = datetime.fromisoformat(pt["time"]) if pt.get("time") else None
        if i > 0:
            prev = points[i - 1]
            step_d = haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            cum_dist += step_d
            if t_cur and prev_t:
                dt_s = (t_cur - prev_t).total_seconds()
                if dt_s > 0:
                    total_time += dt_s
                    if pt.get("speed_mps") is None:
                        pt["speed_mps"] = round(min(step_d / dt_s, 45.0), 3)
                    if (pt.get("speed_mps") or 0.0) > 0.35:
                        moving_time += dt_s
            ele_prev = prev.get("ele_raw")
            ele_cur = pt.get("ele_raw")
            if ele_prev is not None and ele_cur is not None and step_d > 2.0:
                pt["grade_pct"] = round(((ele_cur - ele_prev) / step_d) * 100.0, 1)
        pt["dist_m"] = round(cum_dist, 2)
        if pt.get("hr") is not None:
            hrs.append(int(pt["hr"]))
        if pt.get("cadence") is not None:
            cadences.append(float(pt["cadence"]))
        if pt.get("power") is not None:
            powers.append(float(pt["power"]))
        if t_cur:
            prev_t = t_cur

    smooth_speeds(points)
    speeds = [p["speed_mps"] for p in points if p.get("speed_mps") is not None]
    gain, loss = compute_elevation_stats([p.get("ele_raw") for p in points])

    avg_speed = (cum_dist / moving_time) if moving_time > 0 else (sum(speeds) / len(speeds) if speeds else 0.0)
    stats = {
        "distance_m": round(cum_dist, 1),
        "duration_sec": round(total_time, 1),
        "moving_duration_sec": round(moving_time or total_time, 1),
        "elevation_gain_m": round(gain, 1),
        "elevation_loss_m": round(loss, 1),
        "avg_speed_mps": round(avg_speed, 3),
        "max_speed_mps": round(max(speeds) if speeds else 0.0, 3),
        "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
        "max_hr": max(hrs) if hrs else None,
        "avg_cadence": round(sum(cadences) / len(cadences), 1) if cadences else None,
        "avg_power": round(sum(powers) / len(powers), 1) if powers else None,
    }
    return points, stats


def parse_gpx_bytes(raw: bytes, filename: str = "upload.gpx") -> dict[str, Any]:
    gpx = gpxpy.parse(raw.decode("utf-8", errors="replace"))
    tracks_out: list[dict[str, Any]] = []
    waypoints_out: list[dict[str, Any]] = []

    for wpt in gpx.waypoints:
        waypoints_out.append({
            "lat": wpt.latitude,
            "lon": wpt.longitude,
            "ele": wpt.elevation,
            "name": wpt.name or "Veipunkt",
            "symbol": wpt.symbol or "pin",
            "time": _iso(wpt.time),
            "description": wpt.description or "",
        })

    for idx, trk in enumerate(gpx.tracks):
        pts: list[dict[str, Any]] = []
        for seg in trk.segments:
            for p in seg.points:
                hr = None
                cad = None
                for ext in p.extensions:
                    for child in ext.iter():
                        tag = child.tag.lower().split("}")[-1]
                        if tag in ("hr", "heartrate") and child.text:
                            try:
                                hr = int(float(child.text))
                            except ValueError:
                                pass
                        elif tag in ("cad", "cadence") and child.text:
                            try:
                                cad = float(child.text)
                            except ValueError:
                                pass
                pts.append({
                    "lat": p.latitude,
                    "lon": p.longitude,
                    "ele_raw": round(p.elevation, 2) if p.elevation is not None else None,
                    "ele_corrected": None,
                    "time": _iso(p.time),
                    "speed_mps": round(p.speed, 3) if getattr(p, "speed", None) is not None else None,
                    "hr": hr,
                    "cadence": cad,
                    "power": None,
                })
        if not pts:
            continue
        t_name = trk.name or (f"Spor {idx + 1}" if len(gpx.tracks) > 1 else Path(filename).stem)
        role = _detect_track_role(t_name, idx)
        enriched, stats = _enrich_points(pts)
        tracks_out.append({
            "track_name": t_name,
            "track_role": role,
            "color": TRACK_PALETTE[idx % len(TRACK_PALETTE)],
            "points": enriched,
            "waypoints": waypoints_out if idx == 0 else [],
            "stats": stats,
        })

    # Fallback if GPX only has <rte>
    if not tracks_out and gpx.routes:
        for idx, rte in enumerate(gpx.routes):
            pts = [
                {
                    "lat": p.latitude,
                    "lon": p.longitude,
                    "ele_raw": round(p.elevation, 2) if p.elevation is not None else None,
                    "ele_corrected": None,
                    "time": _iso(p.time),
                    "speed_mps": None,
                    "hr": None,
                    "cadence": None,
                    "power": None,
                }
                for p in rte.points
            ]
            if pts:
                enriched, stats = _enrich_points(pts)
                tracks_out.append({
                    "track_name": rte.name or Path(filename).stem,
                    "track_role": "primary",
                    "color": TRACK_PALETTE[idx % len(TRACK_PALETTE)],
                    "points": enriched,
                    "waypoints": waypoints_out if idx == 0 else [],
                    "stats": stats,
                })

    primary = tracks_out[0]["stats"] if tracks_out else {}
    start_time = None
    for t in tracks_out:
        for p in t["points"]:
            if p.get("time"):
                start_time = p["time"]
                break
        if start_time:
            break

    creator = gpx.creator or ""
    roles = [t["track_role"] for t in tracks_out]
    act_name = gpx.name or (tracks_out[0]["track_name"] if tracks_out else Path(filename).stem)
    device_type = _detect_device_type(creator, roles, act_name)
    act_type = "hunting_dog_track" if (device_type == "alpha" or len(tracks_out) > 1) else "hiking"
    start_estimated = not bool(start_time)
    if start_estimated:
        logger.warning("Fant ingen starttid i %s – bruker estimert nåtid.", filename)
        start_time = datetime.now(timezone.utc).isoformat()

    return {
        "name": act_name,
        "activity_type": act_type,
        "device_name": creator or ("Garmin Alpha GPX" if device_type == "alpha" else "GPX Device"),
        "device_type": device_type,
        "start_time": start_time,
        "start_time_estimated": start_estimated,
        "duration_sec": primary.get("duration_sec", 0.0),
        "moving_duration_sec": primary.get("moving_duration_sec", 0.0),
        "distance_m": primary.get("distance_m", 0.0),
        "elevation_gain_m": primary.get("elevation_gain_m", 0.0),
        "elevation_loss_m": primary.get("elevation_loss_m", 0.0),
        "avg_speed_mps": primary.get("avg_speed_mps", 0.0),
        "max_speed_mps": primary.get("max_speed_mps", 0.0),
        "avg_hr": primary.get("avg_hr"),
        "max_hr": primary.get("max_hr"),
        "avg_cadence": primary.get("avg_cadence"),
        "avg_power": primary.get("avg_power"),
        "has_gps": bool(tracks_out),
        "tracks": tracks_out,
    }


def _read_zip_entry_bounded(zf: zipfile.ZipFile, name: str, max_bytes: int) -> bytes:
    max_unzipped_mb = config.settings.max_unzipped_mb
    info = zf.getinfo(name)
    if info.file_size > max_bytes:
        raise ValueError(f"Utpakket innhold overskrider maks størrelse ({max_unzipped_mb} MB).")
    with zf.open(info, "r") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Utpakket innhold overskrider maks størrelse ({max_unzipped_mb} MB).")
    return data


def _unpack_fit_if_zip(raw: bytes, max_unzipped_bytes: int | None = None) -> bytes:
    if raw[:2] == b"PK":
        limit = max_unzipped_bytes if max_unzipped_bytes is not None else max(1, config.settings.max_unzipped_mb) * 1024 * 1024
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for name in zf.namelist():
                if name.lower().endswith(".fit"):
                    return _read_zip_entry_bounded(zf, name, limit)
    return raw


def parse_fit_bytes(raw: bytes, filename: str = "upload.fit") -> dict[str, Any]:
    fit_bytes = _unpack_fit_if_zip(raw)
    points: list[dict[str, Any]] = []
    session_meta: dict[str, Any] = {}
    device_names: list[str] = []

    with fitdecode.FitReader(io.BytesIO(fit_bytes)) as fit:
        for frame in fit:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                continue
            if frame.name == "device_info":
                prod = frame.get_value("product_name", fallback=None) or frame.get_value("garmin_product", fallback=None)
                if prod:
                    device_names.append(str(prod))
            elif frame.name == "session":
                session_meta = {
                    "sport": str(frame.get_value("sport", fallback="other")),
                    "sub_sport": str(frame.get_value("sub_sport", fallback="")),
                    "start_time": _iso(frame.get_value("start_time", fallback=None)),
                    "total_elapsed_time": frame.get_value("total_elapsed_time", fallback=None),
                    "total_timer_time": frame.get_value("total_timer_time", fallback=None),
                    "total_distance": frame.get_value("total_distance", fallback=None),
                    "total_ascent": frame.get_value("total_ascent", fallback=None),
                    "total_descent": frame.get_value("total_descent", fallback=None),
                    "total_calories": frame.get_value("total_calories", fallback=None),
                    "avg_heart_rate": frame.get_value("avg_heart_rate", fallback=None),
                    "max_heart_rate": frame.get_value("max_heart_rate", fallback=None),
                    "avg_speed": frame.get_value("enhanced_avg_speed", fallback=None) or frame.get_value("avg_speed", fallback=None),
                    "max_speed": frame.get_value("enhanced_max_speed", fallback=None) or frame.get_value("max_speed", fallback=None),
                    "total_training_effect": frame.get_value("total_training_effect", fallback=None),
                    "total_anaerobic_training_effect": frame.get_value("total_anaerobic_training_effect", fallback=None),
                }
            elif frame.name == "record":
                lat_sc = frame.get_value("position_lat", fallback=None)
                lon_sc = frame.get_value("position_long", fallback=None)
                if lat_sc is None or lon_sc is None:
                    continue
                lat = lat_sc * SEMICIRCLE_TO_DEG
                lon = lon_sc * SEMICIRCLE_TO_DEG
                if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (math.isclose(lat, 0.0) and math.isclose(lon, 0.0)):
                    continue
                ele = frame.get_value("enhanced_altitude", fallback=None)
                if ele is None:
                    ele = frame.get_value("altitude", fallback=None)
                spd = frame.get_value("enhanced_speed", fallback=None)
                if spd is None:
                    spd = frame.get_value("speed", fallback=None)
                points.append({
                    "lat": round(lat, 7),
                    "lon": round(lon, 7),
                    "ele_raw": round(float(ele), 2) if ele is not None else None,
                    "ele_corrected": None,
                    "time": _iso(frame.get_value("timestamp", fallback=None)),
                    "speed_mps": round(float(spd), 3) if spd is not None else None,
                    "hr": frame.get_value("heart_rate", fallback=None),
                    "cadence": frame.get_value("cadence", fallback=None),
                    "power": frame.get_value("power", fallback=None),
                })

    enriched, stats = _enrich_points(points)
    device_name = device_names[0] if device_names else "Garmin FIT Device"
    act_name = Path(filename).stem.replace("_", " ")
    device_type = _detect_device_type(device_name, ["primary"], act_name)
    sport = (session_meta.get("sport") or "other").lower()

    tracks = []
    if enriched:
        tracks.append({
            "track_name": act_name,
            "track_role": "handler" if device_type == "alpha" else "primary",
            "color": TRACK_PALETTE[0],
            "points": enriched,
            "waypoints": [],
            "stats": stats,
        })

    raw_start = session_meta.get("start_time") or (enriched[0]["time"] if enriched and enriched[0].get("time") else None)
    start_estimated = not bool(raw_start)
    if start_estimated:
        logger.warning("Fant ingen starttid i %s – bruker estimert nåtid.", filename)
        raw_start = datetime.now(timezone.utc).isoformat()

    return {
        "name": act_name,
        "activity_type": sport,
        "device_name": device_name,
        "device_type": device_type,
        "start_time": raw_start,
        "start_time_estimated": start_estimated,
        "duration_sec": float(session_meta.get("total_elapsed_time") or stats.get("duration_sec") or 0.0),
        "moving_duration_sec": float(session_meta.get("total_timer_time") or stats.get("moving_duration_sec") or 0.0),
        "distance_m": float(session_meta.get("total_distance") or stats.get("distance_m") or 0.0),
        "elevation_gain_m": float(session_meta.get("total_ascent") or stats.get("elevation_gain_m") or 0.0),
        "elevation_loss_m": float(session_meta.get("total_descent") or stats.get("elevation_loss_m") or 0.0),
        "avg_speed_mps": float(session_meta.get("avg_speed") or stats.get("avg_speed_mps") or 0.0),
        "max_speed_mps": float(session_meta.get("max_speed") or stats.get("max_speed_mps") or 0.0),
        "avg_hr": session_meta.get("avg_heart_rate") or stats.get("avg_hr"),
        "max_hr": session_meta.get("max_heart_rate") or stats.get("max_hr"),
        "calories": session_meta.get("total_calories"),
        "avg_cadence": stats.get("avg_cadence"),
        "avg_power": stats.get("avg_power"),
        "training_effect_aerobic": session_meta.get("total_training_effect"),
        "training_effect_anaerobic": session_meta.get("total_anaerobic_training_effect"),
        "has_gps": bool(enriched),
        "tracks": tracks,
        "raw_metadata": session_meta,
    }


def _local_tag(el: ET.Element) -> str:
    return el.tag.split("}")[-1].lower()


def _parse_kml_coords_points(coord_text: str) -> list[dict[str, Any]]:
    pts: list[dict[str, Any]] = []
    for token in coord_text.strip().split():
        parts = token.split(",")
        if len(parts) >= 2:
            pts.append({
                "lon": float(parts[0]),
                "lat": float(parts[1]),
                "ele_raw": float(parts[2]) if len(parts) > 2 else None,
                "ele_corrected": None,
                "time": None,
                "speed_mps": None,
                "hr": None,
                "cadence": None,
                "power": None,
            })
    return pts


def _parse_kml_gx_track_points(track_el: ET.Element) -> list[dict[str, Any]]:
    whens = [(c.text or "").strip() for c in track_el if _local_tag(c) == "when"]
    coords = [(c.text or "").strip() for c in track_el if _local_tag(c) == "coord"]
    pts: list[dict[str, Any]] = []
    for i, coord_str in enumerate(coords):
        parts = coord_str.split()
        if len(parts) < 2:
            continue
        t_str: str | None = None
        if i < len(whens) and whens[i]:
            try:
                t_str = datetime.fromisoformat(whens[i].replace("Z", "+00:00")).isoformat()
            except ValueError:
                t_str = None
        pts.append({
            "lon": float(parts[0]),
            "lat": float(parts[1]),
            "ele_raw": float(parts[2]) if len(parts) > 2 else None,
            "ele_corrected": None,
            "time": t_str,
            "speed_mps": None,
            "hr": None,
            "cadence": None,
            "power": None,
        })
    return pts


def _parse_iso_time(raw_ts: str | None) -> str | None:
    if not raw_ts or not raw_ts.strip():
        return None
    try:
        return datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def _parse_kml_point_placemark(pm: ET.Element) -> dict[str, Any] | None:
    point_el = next((c for c in pm.iter() if _local_tag(c) == "point"), None)
    if point_el is None:
        return None
    coord_el = next((c for c in point_el.iter() if _local_tag(c) == "coordinates"), None)
    if coord_el is None or not coord_el.text:
        return None
    parts = coord_el.text.strip().split(",")
    if len(parts) < 2:
        return None

    name_el = next((c for c in pm if _local_tag(c) == "name"), None)
    raw_pm_name = (name_el.text or "").strip() if name_el is not None else ""
    style_el = next((c for c in pm if _local_tag(c) == "styleurl"), None)
    style_str = (style_el.text or "").lower() if style_el is not None else ""
    ts_el = next((c for c in pm.iter() if _local_tag(c) == "when"), None)
    ts_str = _parse_iso_time(ts_el.text if ts_el is not None else None)
    desc_el = next((c for c in pm if _local_tag(c) == "description"), None)
    desc_str = (desc_el.text or "").strip() if desc_el is not None else None

    ele: float | None = float(parts[2]) if len(parts) > 2 else None
    if ele is None:
        for d in pm.iter():
            if _local_tag(d) == "data" and (d.attrib.get("name") or "").lower() == "elevation":
                val_el = next((v for v in d if _local_tag(v) == "value"), None)
                if val_el is not None and val_el.text:
                    try:
                        ele = float(val_el.text.strip().split()[0])
                    except ValueError:
                        pass

    lower_name = raw_pm_name.lower()
    if "dog" in style_str or any(k in lower_name for k in ("dog", "hund", "stand", "los", "bjeff", "bark", "treed")):
        sym = "dog"
    elif not raw_pm_name or lower_name in ("veipunkt", "waypoint", "point", "track point", "trackpoint"):
        sym = "trackpoint"
    else:
        sym = "pin"

    return {
        "lon": float(parts[0]),
        "lat": float(parts[1]),
        "ele": ele,
        "name": raw_pm_name or "Veipunkt",
        "symbol": sym,
        "time": ts_str,
        **({"description": desc_str} if desc_str else {}),
        "_consumed": False,
    }


def _collect_kml_placemark_groups(root: ET.Element) -> list[list[ET.Element]]:
    """Group Placemarks by enclosing Folder in document order so track ordering is preserved."""
    groups: list[list[ET.Element]] = []
    pending_non_folder: list[ET.Element] = []

    def flush_pending() -> None:
        if pending_non_folder:
            groups.append(list(pending_non_folder))
            pending_non_folder.clear()

    def walk(el: ET.Element, in_folder: bool) -> None:
        tag = _local_tag(el)
        if tag == "folder":
            flush_pending()
            folder_pms = [c for c in el if _local_tag(c) == "placemark"]
            if folder_pms:
                groups.append(folder_pms)
            for c in el:
                if _local_tag(c) != "placemark":
                    walk(c, True)
            return
        if tag == "placemark":
            if not in_folder:
                pending_non_folder.append(el)
            return
        for c in el:
            walk(c, in_folder)

    walk(root, False)
    flush_pending()
    return groups


def _parse_kml_document(raw: bytes, filename: str = "upload.kml") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    root = ET.fromstring(raw.decode("utf-8", errors="replace"))
    tracks_out: list[dict[str, Any]] = []
    orphan_waypoints: list[dict[str, Any]] = []
    earliest_time: datetime | None = None

    for pm_group in _collect_kml_placemark_groups(root):
        point_items: list[dict[str, Any]] = []
        track_pms: list[ET.Element] = []

        for pm in pm_group:
            has_track = any(_local_tag(c) in ("linestring", "track") for c in pm.iter())
            if has_track:
                track_pms.append(pm)
            pt_item = _parse_kml_point_placemark(pm)
            if pt_item is not None:
                point_items.append(pt_item)

        # Index timestamped Point Placemarks in this group to enrich LineString points
        timed_points = [p for p in point_items if p.get("time")]
        coord_queues: dict[tuple[float, float], deque[dict[str, Any]]] = {}
        for item in timed_points:
            key = (round(item["lon"], 6), round(item["lat"], 6))
            coord_queues.setdefault(key, deque()).append(item)

        group_tracks_start = len(tracks_out)
        for pm in track_pms:
            name_el = next((c for c in pm if _local_tag(c) == "name"), None)
            pm_name = (name_el.text or "").strip() if name_el is not None else f"Spor {len(tracks_out) + 1}"

            pm_point_lists: list[list[dict[str, Any]]] = []
            for line_el in (c for c in pm.iter() if _local_tag(c) == "linestring"):
                coord_el = next((c for c in line_el.iter() if _local_tag(c) == "coordinates"), None)
                if coord_el is not None and coord_el.text:
                    pts = _parse_kml_coords_points(coord_el.text)
                    if pts:
                        for i, pt in enumerate(pts):
                            key = (round(pt["lon"], 6), round(pt["lat"], 6))
                            q = coord_queues.get(key)
                            matched: dict[str, Any] | None = q.popleft() if q else None
                            if (
                                matched is None
                                and len(pts) == len(timed_points)
                                and not timed_points[i]["_consumed"]
                                and haversine_m(pt["lat"], pt["lon"], timed_points[i]["lat"], timed_points[i]["lon"]) < 20.0
                            ):
                                matched = timed_points[i]
                            if matched is not None:
                                pt["time"] = matched["time"]
                                if pt.get("ele_raw") is None and matched.get("ele") is not None:
                                    pt["ele_raw"] = matched["ele"]
                                matched["_consumed"] = True
                        pm_point_lists.append(pts)

            for gx_el in (c for c in pm.iter() if _local_tag(c) == "track"):
                pts = _parse_kml_gx_track_points(gx_el)
                if pts:
                    pm_point_lists.append(pts)

            for seg_idx, pts in enumerate(pm_point_lists):
                for pt in pts:
                    if pt.get("time"):
                        dt = datetime.fromisoformat(pt["time"])
                        if earliest_time is None or dt < earliest_time:
                            earliest_time = dt
                t_idx = len(tracks_out)
                seg_name = pm_name if len(pm_point_lists) == 1 else f"{pm_name} ({seg_idx + 1})"
                enriched, stats = _enrich_points(pts)
                tracks_out.append({
                    "track_name": seg_name,
                    "track_role": _detect_track_role(seg_name, t_idx),
                    "color": TRACK_PALETTE[t_idx % len(TRACK_PALETTE)],
                    "points": enriched,
                    "waypoints": [],
                    "stats": stats,
                })

        # Fallback: reconstruct track only from generic/unnamed trackpoint sequences, never from named POI waypoints
        trackpoint_timed = [p for p in timed_points if p["symbol"] == "trackpoint"]
        if len(tracks_out) == group_tracks_start and len(trackpoint_timed) >= 2:
            ordered = sorted(trackpoint_timed, key=lambda p: p["time"])
            pts = []
            for p in ordered:
                p["_consumed"] = True
                pts.append({
                    "lon": p["lon"],
                    "lat": p["lat"],
                    "ele_raw": p["ele"],
                    "ele_corrected": None,
                    "time": p["time"],
                    "speed_mps": None,
                    "hr": None,
                    "cadence": None,
                    "power": None,
                })
            for pt in pts:
                dt = datetime.fromisoformat(pt["time"])
                if earliest_time is None or dt < earliest_time:
                    earliest_time = dt
            t_idx = len(tracks_out)
            named_fallback = next((p["name"] for p in ordered if p["symbol"] != "trackpoint"), f"Spor {t_idx + 1}")
            enriched, stats = _enrich_points(pts)
            tracks_out.append({
                "track_name": named_fallback,
                "track_role": _detect_track_role(named_fallback, t_idx),
                "color": TRACK_PALETTE[t_idx % len(TRACK_PALETTE)],
                "points": enriched,
                "waypoints": [],
                "stats": stats,
            })

        group_wpts: list[dict[str, Any]] = []
        for item in point_items:
            # Omit generic unnamed trackpoints already merged onto a LineString track
            if item["_consumed"] and item["symbol"] == "trackpoint":
                continue
            wpt = {k: v for k, v in item.items() if k != "_consumed"}
            group_wpts.append(wpt)

        if len(tracks_out) > group_tracks_start:
            tracks_out[group_tracks_start]["waypoints"].extend(group_wpts)
        else:
            orphan_waypoints.extend(group_wpts)

    if tracks_out and orphan_waypoints:
        tracks_out[0]["waypoints"].extend(orphan_waypoints)
        orphan_waypoints = []

    primary = tracks_out[0]["stats"] if tracks_out else {}
    start_estimated = earliest_time is None
    if start_estimated:
        logger.warning("Fant ingen starttid i %s – bruker estimert nåtid.", filename)
    return (
        {
            "name": Path(filename).stem,
            "activity_type": "hunting_dog_track" if len(tracks_out) > 1 else "hiking",
            "device_name": "Garmin Explore KML",
            "device_type": "alpha" if len(tracks_out) > 1 else "handheld",
            "start_time": (earliest_time or datetime.now(timezone.utc)).isoformat(),
            "start_time_estimated": start_estimated,
            "duration_sec": primary.get("duration_sec", 0.0),
            "moving_duration_sec": primary.get("moving_duration_sec", 0.0),
            "distance_m": primary.get("distance_m", 0.0),
            "elevation_gain_m": primary.get("elevation_gain_m", 0.0),
            "elevation_loss_m": primary.get("elevation_loss_m", 0.0),
            "avg_speed_mps": primary.get("avg_speed_mps", 0.0),
            "max_speed_mps": primary.get("max_speed_mps", 0.0),
            "has_gps": bool(tracks_out),
            "tracks": tracks_out,
        },
        orphan_waypoints,
    )


def parse_kml_bytes(raw: bytes, filename: str = "upload.kml") -> dict[str, Any]:
    parsed, _ = _parse_kml_document(raw, filename=filename)
    return parsed


def parse_kmz_bytes(raw: bytes, filename: str = "upload.kmz") -> dict[str, Any]:
    """Parse a KMZ archive (ZIP containing one or more KML documents such as Garmin Explore exports)."""
    max_unzipped_mb = config.settings.max_unzipped_mb
    max_total_bytes = max(1, max_unzipped_mb) * 1024 * 1024
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        kml_names = sorted(
            (n for n in zf.namelist() if n.lower().endswith(".kml") and not n.startswith("__MACOSX/")),
            key=lambda n: (0 if Path(n).name.lower() == "doc.kml" else 1, n),
        )
        if not kml_names:
            raise ValueError(f"Fant ingen KML-fil inni {filename}.")

        declared_total = sum(zf.getinfo(n).file_size for n in kml_names)
        if declared_total > max_total_bytes:
            raise ValueError(f"Utpakket innhold overskrider maks størrelse ({max_unzipped_mb} MB).")

        all_tracks: list[dict[str, Any]] = []
        all_orphan_waypoints: list[dict[str, Any]] = []
        earliest_start: datetime | None = None
        remaining_budget = max_total_bytes

        for kml_name in kml_names:
            kml_bytes = _read_zip_entry_bounded(zf, kml_name, remaining_budget)
            remaining_budget -= len(kml_bytes)
            parsed, unattached_wpts = _parse_kml_document(kml_bytes, filename=filename)
            if unattached_wpts:
                all_orphan_waypoints.extend(unattached_wpts)
            if parsed["tracks"]:
                for tr in parsed["tracks"]:
                    t_idx = len(all_tracks)
                    tr["color"] = TRACK_PALETTE[t_idx % len(TRACK_PALETTE)]
                    tr["track_role"] = _detect_track_role(tr["track_name"], t_idx)
                    all_tracks.append(tr)
            if parsed.get("start_time"):
                try:
                    dt = datetime.fromisoformat(parsed["start_time"].replace("Z", "+00:00"))
                    if earliest_start is None or dt < earliest_start:
                        earliest_start = dt
                except ValueError:
                    pass

    if all_tracks and all_orphan_waypoints:
        all_tracks[0]["waypoints"].extend(all_orphan_waypoints)

    primary = all_tracks[0]["stats"] if all_tracks else {}
    start_estimated = earliest_start is None
    if start_estimated:
        logger.warning("Fant ingen starttid i %s – bruker estimert nåtid.", filename)
    return {
        "name": Path(filename).stem,
        "activity_type": "hunting_dog_track" if len(all_tracks) > 1 else "hiking",
        "device_name": "Garmin Explore KMZ",
        "device_type": "alpha" if len(all_tracks) > 1 else "handheld",
        "start_time": (earliest_start or datetime.now(timezone.utc)).isoformat(),
        "start_time_estimated": start_estimated,
        "duration_sec": primary.get("duration_sec", 0.0),
        "moving_duration_sec": primary.get("moving_duration_sec", 0.0),
        "distance_m": primary.get("distance_m", 0.0),
        "elevation_gain_m": primary.get("elevation_gain_m", 0.0),
        "elevation_loss_m": primary.get("elevation_loss_m", 0.0),
        "avg_speed_mps": primary.get("avg_speed_mps", 0.0),
        "max_speed_mps": primary.get("max_speed_mps", 0.0),
        "has_gps": bool(all_tracks),
        "tracks": all_tracks,
    }


def parse_tcx_bytes(raw: bytes, filename: str = "upload.tcx") -> dict[str, Any]:
    """Parse Training Center XML (.tcx) files (Polar, Suunto, Coros, Garmin)."""
    root = ET.fromstring(raw.decode("utf-8", errors="replace"))
    points: list[dict[str, Any]] = []
    sport = "other"
    start_time = None

    for act in root.iter():
        if act.tag.lower().endswith("activity"):
            sport = (act.attrib.get("Sport") or "other").lower()
            break

    for tp in root.iter():
        if not tp.tag.lower().endswith("trackpoint"):
            continue
        pos = next((c for c in tp if c.tag.lower().endswith("position")), None)
        if pos is None:
            continue
        lat_el = next((c for c in pos if c.tag.lower().endswith("latitudedegrees")), None)
        lon_el = next((c for c in pos if c.tag.lower().endswith("longitudedegrees")), None)
        if lat_el is None or lon_el is None or not lat_el.text or not lon_el.text:
            continue

        time_el = next((c for c in tp if c.tag.lower().endswith("time")), None)
        alt_el = next((c for c in tp if c.tag.lower().endswith("altitudemeters")), None)
        cad_el = next((c for c in tp if c.tag.lower().endswith("cadence")), None)
        hr_val = None
        hr_el = next((c for c in tp if c.tag.lower().endswith("heartratebpm")), None)
        if hr_el is not None:
            v_el = next((c for c in hr_el if c.tag.lower().endswith("value")), None)
            if v_el is not None and v_el.text:
                hr_val = int(float(v_el.text))

        t_str = time_el.text.strip() if time_el is not None and time_el.text else None
        if start_time is None and t_str:
            start_time = t_str

        points.append({
            "lat": round(float(lat_el.text), 7),
            "lon": round(float(lon_el.text), 7),
            "ele_raw": round(float(alt_el.text), 2) if alt_el is not None and alt_el.text else None,
            "ele_corrected": None,
            "time": t_str,
            "speed_mps": None,
            "hr": hr_val,
            "cadence": float(cad_el.text) if cad_el is not None and cad_el.text else None,
            "power": None,
        })

    enriched, stats = _enrich_points(points)
    act_name = Path(filename).stem.replace("_", " ")
    tracks = []
    if enriched:
        tracks.append({
            "track_name": act_name,
            "track_role": "primary",
            "color": TRACK_PALETTE[0],
            "points": enriched,
            "waypoints": [],
            "stats": stats,
        })

    start_estimated = not bool(start_time)
    if start_estimated:
        logger.warning("Fant ingen starttid i %s – bruker estimert nåtid.", filename)
        start_time = datetime.now(timezone.utc).isoformat()

    return {
        "name": act_name,
        "activity_type": sport,
        "device_name": "TCX Device",
        "device_type": "watch",
        "start_time": start_time,
        "start_time_estimated": start_estimated,
        "duration_sec": stats.get("duration_sec", 0.0),
        "moving_duration_sec": stats.get("moving_duration_sec", 0.0),
        "distance_m": stats.get("distance_m", 0.0),
        "elevation_gain_m": stats.get("elevation_gain_m", 0.0),
        "elevation_loss_m": stats.get("elevation_loss_m", 0.0),
        "avg_speed_mps": stats.get("avg_speed_mps", 0.0),
        "max_speed_mps": stats.get("max_speed_mps", 0.0),
        "avg_hr": stats.get("avg_hr"),
        "max_hr": stats.get("max_hr"),
        "avg_cadence": stats.get("avg_cadence"),
        "has_gps": bool(enriched),
        "tracks": tracks,
    }


def parse_activity_file(raw: bytes, filename: str) -> dict[str, Any]:
    lower = filename.lower()
    if lower.endswith(".gpx"):
        return parse_gpx_bytes(raw, filename)
    if lower.endswith(".fit") or lower.endswith(".zip"):
        return parse_fit_bytes(raw, filename)
    if lower.endswith(".kml"):
        return parse_kml_bytes(raw, filename)
    if lower.endswith(".kmz"):
        return parse_kmz_bytes(raw, filename)
    if lower.endswith(".tcx"):
        return parse_tcx_bytes(raw, filename)
    raise ValueError(f"Ikke støttet filformat for {filename}. Bruk .gpx, .fit, .tcx, .kml eller .kmz.")
