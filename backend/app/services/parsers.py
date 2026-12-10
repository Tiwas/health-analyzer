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
from defusedxml.common import DefusedXmlException

import fitdecode
import gpxpy

from .. import config
from ..errors import DomainError
from .geo import haversine_m, compute_elevation_stats, smooth_speeds
from .numbers import optional_float

logger = logging.getLogger(__name__)

MAX_XML_DEPTH = 64
MAX_KMZ_KML_FILES = 50
MAX_ZIP_ENTRIES = 1000


def _check_zip_entry_count(raw: bytes) -> None:
    if raw.count(b"PK\x01\x02") > MAX_ZIP_ENTRIES:
        raise DomainError(
            "ZIP_TOO_MANY_ENTRIES",
            f"ZIP archive contains too many entries (max {MAX_ZIP_ENTRIES}).",
            status_code=400,
            max_entries=MAX_ZIP_ENTRIES,
        )


def _check_xml_size(raw: bytes) -> None:
    max_xml_mb = max(1, config.settings.max_xml_mb)
    if len(raw) > max_xml_mb * 1024 * 1024:
        raise DomainError(
            "XML_TOO_LARGE",
            f"XML document exceeds maximum allowed size ({max_xml_mb} MB).",
            status_code=400,
            max_mb=max_xml_mb,
        )


def _iterparse_xml_events(raw: bytes):
    """Stream XML start/end events via defusedxml while enforcing element count, depth, and DTD/entity bans."""
    _check_xml_size(raw)
    max_elements = max(1, config.settings.max_xml_elements)
    count = 0
    depth = 0
    try:
        for event, elem in ET.iterparse(
            io.BytesIO(raw),
            events=("start", "end"),
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        ):
            if event == "start":
                count += 1
                if count > max_elements:
                    raise DomainError(
                        "XML_TOO_MANY_ELEMENTS",
                        f"XML document exceeds maximum allowed element count ({max_elements}).",
                        status_code=400,
                        max_elements=max_elements,
                    )
                depth += 1
                if depth > MAX_XML_DEPTH:
                    raise DomainError(
                        "XML_TOO_DEEP",
                        f"XML nesting depth exceeds maximum allowed ({MAX_XML_DEPTH}).",
                        status_code=400,
                        max_depth=MAX_XML_DEPTH,
                    )
            else:
                depth = max(0, depth - 1)
            yield event, elem
    except DefusedXmlException as exc:
        raise DomainError(
            "XML_FORBIDDEN_CONSTRUCT",
            "XML DTD or entity declarations are not allowed.",
            status_code=400,
        ) from exc


def _validate_xml_stream(raw: bytes) -> None:
    """Validate XML payload with defusedxml streaming (no DTD/entities, bounded element count)."""
    stack: list[Any] = []
    for event, elem in _iterparse_xml_events(raw):
        if event == "start":
            stack.append(elem)
        else:
            if stack:
                stack.pop()
            elem.clear()
            if stack:
                try:
                    stack[-1].remove(elem)
                except ValueError:
                    pass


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
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _build_activity_summary(
    *,
    name: str,
    activity_type: str,
    device_name: str,
    device_type: str,
    start_time: str | None,
    filename: str,
    tracks: list[dict[str, Any]],
    primary_stats: dict[str, Any] | None = None,
    duration_sec: float | None = None,
    moving_duration_sec: float | None = None,
    distance_m: float | None = None,
    elevation_gain_m: float | None = None,
    elevation_loss_m: float | None = None,
    avg_speed_mps: float | None = None,
    max_speed_mps: float | None = None,
    avg_hr: int | None = None,
    max_hr: int | None = None,
    calories: int | None = None,
    avg_cadence: float | None = None,
    avg_power: float | None = None,
    training_effect_aerobic: float | None = None,
    training_effect_anaerobic: float | None = None,
    raw_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble standardized activity summary dictionary shared by all file parsers."""
    st = primary_stats or {}
    estimated = not bool(start_time)
    if estimated:
        logger.warning("Fant ingen starttid i %s – bruker estimert nåtid.", filename)
        resolved_start = datetime.now(timezone.utc).isoformat()
    else:
        resolved_start = str(start_time)

    def _pick_float(explicit: float | None, stat_key: str) -> float | None:
        return optional_float(explicit if explicit is not None else st.get(stat_key))

    return {
        "name": name,
        "activity_type": activity_type,
        "device_name": device_name,
        "device_type": device_type,
        "start_time": resolved_start,
        "start_time_estimated": estimated,
        "duration_sec": _pick_float(duration_sec, "duration_sec"),
        "moving_duration_sec": _pick_float(moving_duration_sec, "moving_duration_sec"),
        "distance_m": _pick_float(distance_m, "distance_m"),
        "elevation_gain_m": _pick_float(elevation_gain_m, "elevation_gain_m"),
        "elevation_loss_m": _pick_float(elevation_loss_m, "elevation_loss_m"),
        "avg_speed_mps": _pick_float(avg_speed_mps, "avg_speed_mps"),
        "max_speed_mps": _pick_float(max_speed_mps, "max_speed_mps"),
        "avg_hr": avg_hr if avg_hr is not None else st.get("avg_hr"),
        "max_hr": max_hr if max_hr is not None else st.get("max_hr"),
        "calories": calories,
        "avg_cadence": avg_cadence if avg_cadence is not None else st.get("avg_cadence"),
        "avg_power": avg_power if avg_power is not None else st.get("avg_power"),
        "training_effect_aerobic": training_effect_aerobic,
        "training_effect_anaerobic": training_effect_anaerobic,
        "has_gps": bool(tracks),
        "tracks": tracks,
        "raw_metadata": raw_metadata or {},
    }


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
        return [], {
            "distance_m": 0.0,
            "elevation_gain_m": None,
            "elevation_loss_m": None,
            "avg_speed_mps": None,
            "max_speed_mps": None,
        }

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
    eles = [p.get("ele_raw") for p in points]
    has_ele = sum(1 for e in eles if e is not None) >= 2
    gain, loss = compute_elevation_stats(eles) if has_ele else (None, None)

    avg_speed = (cum_dist / moving_time) if moving_time > 0 else (sum(speeds) / len(speeds) if speeds else 0.0)
    stats = {
        "distance_m": round(cum_dist, 1),
        "duration_sec": round(total_time, 1),
        "moving_duration_sec": round(moving_time or total_time, 1),
        "elevation_gain_m": round(gain, 1) if gain is not None else None,
        "elevation_loss_m": round(loss, 1) if loss is not None else None,
        "avg_speed_mps": round(avg_speed, 3),
        "max_speed_mps": round(max(speeds) if speeds else 0.0, 3),
        "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
        "max_hr": max(hrs) if hrs else None,
        "avg_cadence": round(sum(cadences) / len(cadences), 1) if cadences else None,
        "avg_power": round(sum(powers) / len(powers), 1) if powers else None,
    }
    return points, stats


def parse_gpx_bytes(raw: bytes, filename: str = "upload.gpx") -> dict[str, Any]:
    _validate_xml_stream(raw)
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

    return _build_activity_summary(
        name=act_name,
        activity_type=act_type,
        device_name=creator or ("Garmin Alpha GPX" if device_type == "alpha" else "GPX Device"),
        device_type=device_type,
        start_time=start_time,
        filename=filename,
        tracks=tracks_out,
        primary_stats=primary,
    )


def _read_zip_entry_bounded(zf: zipfile.ZipFile, name: str, max_bytes: int) -> bytes:
    max_unzipped_mb = max(1, config.settings.max_unzipped_mb)
    info = zf.getinfo(name)
    if info.file_size > max_bytes:
        raise DomainError(
            "ZIP_TOO_LARGE",
            f"Extracted archive exceeds maximum allowed size ({max_unzipped_mb} MB).",
            status_code=400,
            max_mb=max_unzipped_mb,
        )
    with zf.open(info, "r") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise DomainError(
            "ZIP_TOO_LARGE",
            f"Extracted archive exceeds maximum allowed size ({max_unzipped_mb} MB).",
            status_code=400,
            max_mb=max_unzipped_mb,
        )
    return data


def _unpack_fit_if_zip(raw: bytes, max_unzipped_bytes: int | None = None, filename: str = "upload.zip") -> bytes:
    if raw[:2] == b"PK":
        _check_zip_entry_count(raw)
        limit = max_unzipped_bytes if max_unzipped_bytes is not None else max(1, config.settings.max_unzipped_mb) * 1024 * 1024
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for name in zf.namelist():
                if name.lower().endswith(".fit"):
                    return _read_zip_entry_bounded(zf, name, limit)
            raise DomainError(
                "ZIP_NO_FIT",
                f"No FIT file found inside {filename}.",
                status_code=400,
                filename=filename,
            )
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

    return _build_activity_summary(
        name=act_name,
        activity_type=sport,
        device_name=device_name,
        device_type=device_type,
        start_time=raw_start,
        filename=filename,
        tracks=tracks,
        primary_stats=stats,
        duration_sec=float(session_meta.get("total_elapsed_time") or stats.get("duration_sec") or 0.0),
        moving_duration_sec=float(session_meta.get("total_timer_time") or stats.get("moving_duration_sec") or 0.0),
        distance_m=float(session_meta.get("total_distance") or stats.get("distance_m") or 0.0),
        elevation_gain_m=float(session_meta.get("total_ascent") or stats.get("elevation_gain_m") or 0.0),
        elevation_loss_m=float(session_meta.get("total_descent") or stats.get("elevation_loss_m") or 0.0),
        avg_speed_mps=float(session_meta.get("avg_speed") or stats.get("avg_speed_mps") or 0.0),
        max_speed_mps=float(session_meta.get("max_speed") or stats.get("max_speed_mps") or 0.0),
        avg_hr=session_meta.get("avg_heart_rate"),
        max_hr=session_meta.get("max_heart_rate"),
        calories=session_meta.get("total_calories"),
        training_effect_aerobic=session_meta.get("total_training_effect"),
        training_effect_anaerobic=session_meta.get("total_anaerobic_training_effect"),
        raw_metadata=session_meta,
    )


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
            t_str = _parse_iso_time(whens[i])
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
        dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.isoformat()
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


def _extract_kml_track_placemark(pm: Any) -> dict[str, Any] | None:
    has_track = any(_local_tag(c) in ("linestring", "track") for c in pm.iter())
    if not has_track:
        return None
    name_el = next((c for c in pm if _local_tag(c) == "name"), None)
    pm_name = (name_el.text or "").strip() if name_el is not None else ""
    linestrings: list[list[dict[str, Any]]] = []
    for line_el in (c for c in pm.iter() if _local_tag(c) == "linestring"):
        coord_el = next((c for c in line_el.iter() if _local_tag(c) == "coordinates"), None)
        if coord_el is not None and coord_el.text:
            pts = _parse_kml_coords_points(coord_el.text)
            if pts:
                linestrings.append(pts)
    gx_tracks: list[list[dict[str, Any]]] = []
    for gx_el in (c for c in pm.iter() if _local_tag(c) == "track"):
        pts = _parse_kml_gx_track_points(gx_el)
        if pts:
            gx_tracks.append(pts)
    if not linestrings and not gx_tracks:
        return None
    return {"name": pm_name, "linestrings": linestrings, "gx_tracks": gx_tracks}


def _release_xml_elem(el: Any, elem_stack: list[Any]) -> None:
    """Clear an XML element and detach it from its parent to keep streaming memory bounded."""
    el.clear()
    if elem_stack:
        try:
            elem_stack[-1].remove(el)
        except ValueError:
            pass


def _stream_kml_placemark_groups(raw: bytes) -> list[dict[str, list[dict[str, Any]]]]:
    """Stream KML via defusedxml iterparse, grouping extracted Placemark data by enclosing Folder."""
    groups: list[dict[str, list[dict[str, Any]]]] = []
    pending_non_folder: dict[str, list[dict[str, Any]]] = {"tracks": [], "points": []}
    folder_stack: list[dict[str, list[dict[str, Any]]]] = []
    elem_stack: list[Any] = []
    in_placemark_depth = 0

    def flush_pending() -> None:
        if pending_non_folder["tracks"] or pending_non_folder["points"]:
            groups.append({
                "tracks": list(pending_non_folder["tracks"]),
                "points": list(pending_non_folder["points"]),
            })
            pending_non_folder["tracks"].clear()
            pending_non_folder["points"].clear()

    for event, elem in _iterparse_xml_events(raw):
        tag = _local_tag(elem)
        if event == "start":
            elem_stack.append(elem)
            if tag == "placemark":
                in_placemark_depth += 1
            elif tag == "folder" and in_placemark_depth == 0:
                flush_pending()
                bucket: dict[str, list[dict[str, Any]]] = {"tracks": [], "points": []}
                groups.append(bucket)
                folder_stack.append(bucket)
        else:
            if elem_stack:
                elem_stack.pop()
            if tag == "placemark":
                in_placemark_depth = max(0, in_placemark_depth - 1)
                if in_placemark_depth == 0:
                    target = folder_stack[-1] if folder_stack else pending_non_folder
                    trk_data = _extract_kml_track_placemark(elem)
                    if trk_data is not None:
                        target["tracks"].append(trk_data)
                    pt_item = _parse_kml_point_placemark(elem)
                    if pt_item is not None:
                        target["points"].append(pt_item)
                    _release_xml_elem(elem, elem_stack)
            elif tag == "folder" and in_placemark_depth == 0:
                if folder_stack:
                    folder_stack.pop()
                _release_xml_elem(elem, elem_stack)
            elif in_placemark_depth == 0:
                _release_xml_elem(elem, elem_stack)

    flush_pending()
    return [g for g in groups if g["tracks"] or g["points"]]


def _parse_kml_document(raw: bytes, filename: str = "upload.kml") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    tracks_out: list[dict[str, Any]] = []
    orphan_waypoints: list[dict[str, Any]] = []
    earliest_time: datetime | None = None

    for group in _stream_kml_placemark_groups(raw):
        point_items = group["points"]
        track_pms = group["tracks"]

        # Index timestamped Point Placemarks in this group to enrich LineString points
        timed_points = [p for p in point_items if p.get("time")]
        coord_queues: dict[tuple[float, float], deque[dict[str, Any]]] = {}
        for item in timed_points:
            key = (round(item["lon"], 6), round(item["lat"], 6))
            coord_queues.setdefault(key, deque()).append(item)

        group_tracks_start = len(tracks_out)
        for pm in track_pms:
            pm_name = pm["name"] or f"Spor {len(tracks_out) + 1}"

            pm_point_lists: list[list[dict[str, Any]]] = []
            for pts in pm["linestrings"]:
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

            for pts in pm["gx_tracks"]:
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
    return (
        _build_activity_summary(
            name=Path(filename).stem,
            activity_type="hunting_dog_track" if len(tracks_out) > 1 else "hiking",
            device_name="Garmin Explore KML",
            device_type="alpha" if len(tracks_out) > 1 else "handheld",
            start_time=earliest_time.isoformat() if earliest_time is not None else None,
            filename=filename,
            tracks=tracks_out,
            primary_stats=primary,
        ),
        orphan_waypoints,
    )


def parse_kml_bytes(raw: bytes, filename: str = "upload.kml") -> dict[str, Any]:
    parsed, _ = _parse_kml_document(raw, filename=filename)
    return parsed


def parse_kmz_bytes(raw: bytes, filename: str = "upload.kmz") -> dict[str, Any]:
    """Parse a KMZ archive (ZIP containing one or more KML documents such as Garmin Explore exports)."""
    _check_zip_entry_count(raw)
    max_unzipped_mb = min(max(1, config.settings.max_unzipped_mb), max(1, config.settings.max_xml_mb))
    max_total_bytes = max_unzipped_mb * 1024 * 1024
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        kml_names = sorted(
            (n for n in zf.namelist() if n.lower().endswith(".kml") and not n.startswith("__MACOSX/")),
            key=lambda n: (0 if Path(n).name.lower() == "doc.kml" else 1, n),
        )
        if not kml_names:
            raise DomainError(
                "KMZ_NO_KML",
                f"No KML file found inside {filename}.",
                status_code=400,
                filename=filename,
            )

        if len(kml_names) > MAX_KMZ_KML_FILES:
            raise DomainError(
                "KMZ_TOO_MANY_FILES",
                f"KMZ archive contains too many KML files (max {MAX_KMZ_KML_FILES}).",
                status_code=400,
                max_files=MAX_KMZ_KML_FILES,
            )

        declared_total = sum(zf.getinfo(n).file_size for n in kml_names)
        if declared_total > max_total_bytes:
            raise DomainError(
                "ZIP_TOO_LARGE",
                f"Extracted archive exceeds maximum allowed size ({max_unzipped_mb} MB).",
                status_code=400,
                max_mb=max_unzipped_mb,
            )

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
            if parsed.get("start_time") and not parsed.get("start_time_estimated"):
                try:
                    dt = datetime.fromisoformat(parsed["start_time"].replace("Z", "+00:00"))
                    if earliest_start is None or dt < earliest_start:
                        earliest_start = dt
                except ValueError:
                    pass

    if all_tracks and all_orphan_waypoints:
        all_tracks[0]["waypoints"].extend(all_orphan_waypoints)

    primary = all_tracks[0]["stats"] if all_tracks else {}
    return _build_activity_summary(
        name=Path(filename).stem,
        activity_type="hunting_dog_track" if len(all_tracks) > 1 else "hiking",
        device_name="Garmin Explore KMZ",
        device_type="alpha" if len(all_tracks) > 1 else "handheld",
        start_time=earliest_start.isoformat() if earliest_start is not None else None,
        filename=filename,
        tracks=all_tracks,
        primary_stats=primary,
    )


def parse_tcx_bytes(raw: bytes, filename: str = "upload.tcx") -> dict[str, Any]:
    """Parse Training Center XML (.tcx) files (Polar, Suunto, Coros, Garmin) using streaming iterparse."""
    points: list[dict[str, Any]] = []
    sport = "other"
    start_time = None
    total_calories: int | None = None
    elem_stack: list[Any] = []
    in_trackpoint_depth = 0

    for event, elem in _iterparse_xml_events(raw):
        tag = _local_tag(elem)
        if event == "start":
            elem_stack.append(elem)
            if tag == "trackpoint":
                in_trackpoint_depth += 1
            elif tag == "activity" and sport == "other":
                sport = (elem.attrib.get("Sport") or "other").lower()
            continue

        if elem_stack:
            elem_stack.pop()

        if tag == "calories" and in_trackpoint_depth == 0:
            if elem.text:
                try:
                    total_calories = (total_calories or 0) + int(float(elem.text.strip()))
                except ValueError:
                    pass
            _release_xml_elem(elem, elem_stack)
        elif tag == "trackpoint":
            in_trackpoint_depth = max(0, in_trackpoint_depth - 1)
            if in_trackpoint_depth == 0:
                pos = next((c for c in elem if _local_tag(c) == "position"), None)
                if pos is not None:
                    lat_el = next((c for c in pos if _local_tag(c) == "latitudedegrees"), None)
                    lon_el = next((c for c in pos if _local_tag(c) == "longitudedegrees"), None)
                    if lat_el is not None and lon_el is not None and lat_el.text and lon_el.text:
                        time_el = next((c for c in elem if _local_tag(c) == "time"), None)
                        alt_el = next((c for c in elem if _local_tag(c) == "altitudemeters"), None)
                        cad_el = next((c for c in elem if _local_tag(c) == "cadence"), None)
                        hr_val = None
                        hr_el = next((c for c in elem if _local_tag(c) == "heartratebpm"), None)
                        if hr_el is not None:
                            v_el = next((c for c in hr_el if _local_tag(c) == "value"), None)
                            if v_el is not None and v_el.text:
                                hr_val = int(float(v_el.text))

                        t_str = _parse_iso_time(time_el.text) if time_el is not None and time_el.text else None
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
                _release_xml_elem(elem, elem_stack)
        elif in_trackpoint_depth == 0:
            _release_xml_elem(elem, elem_stack)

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

    return _build_activity_summary(
        name=act_name,
        activity_type=sport,
        device_name="TCX Device",
        device_type="watch",
        start_time=start_time,
        filename=filename,
        tracks=tracks,
        primary_stats=stats,
        calories=total_calories,
    )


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
    raise DomainError(
        "UNSUPPORTED_FILE_FORMAT",
        f"Unsupported file format for {filename}. Use .gpx, .fit, .tcx, .kml, or .kmz.",
        status_code=400,
        filename=filename,
    )
