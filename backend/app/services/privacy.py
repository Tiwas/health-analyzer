from __future__ import annotations

import json
import logging
import math
import secrets
from typing import Any

from ..db import get_conn
from .geo import (
    apply_privacy_mask,
    privacy_anchors,
    resolve_privacy_zone,
    rezero_track_distances,
)

logger = logging.getLogger(__name__)

DEFAULT_PRIVACY_RADIUS_M = 300.0
MAX_PRIVACY_RADIUS_M = 10_000.0


def _parse_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def load_privacy_settings(conn: Any | None = None) -> dict[str, Any]:
    """Load privacy zone settings with safe validation and canonical defaults from app_settings."""
    if conn is None:
        with get_conn() as c:
            return load_privacy_settings(c)
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()
    if row is None:
        return {
            "enabled": False,
            "home_lat": None,
            "home_lon": None,
            "radius_m": DEFAULT_PRIVACY_RADIUS_M,
        }
    try:
        parsed = json.loads(row["value"])
    except Exception as exc:
        logger.warning(
            "Could not parse stored privacy_settings (%s); failing closed with default %.1f m start/end masking.",
            type(exc).__name__,
            DEFAULT_PRIVACY_RADIUS_M,
        )
        return {
            "enabled": True,
            "home_lat": None,
            "home_lon": None,
            "radius_m": DEFAULT_PRIVACY_RADIUS_M,
        }
    if not isinstance(parsed, dict):
        logger.warning(
            "Stored privacy_settings is not a JSON object; failing closed with default %.1f m start/end masking.",
            DEFAULT_PRIVACY_RADIUS_M,
        )
        return {
            "enabled": True,
            "home_lat": None,
            "home_lon": None,
            "radius_m": DEFAULT_PRIVACY_RADIUS_M,
        }
    raw = parsed

    raw_enabled = raw.get("enabled")
    if raw_enabled is False:
        enabled = False
    elif raw_enabled is True:
        enabled = True
    else:
        logger.warning(
            "Missing or non-boolean stored privacy enabled=%r; failing closed with masking enabled.",
            raw_enabled,
        )
        enabled = True

    raw_radius = raw.get("radius_m", DEFAULT_PRIVACY_RADIUS_M)
    radius_m = _parse_finite_float(raw_radius)
    if radius_m is None or radius_m <= 0.0:
        logger.warning(
            "Invalid stored privacy radius_m=%r; falling back to default %.1f m.",
            raw_radius,
            DEFAULT_PRIVACY_RADIUS_M,
        )
        radius_m = DEFAULT_PRIVACY_RADIUS_M
    elif radius_m > MAX_PRIVACY_RADIUS_M:
        logger.warning(
            "Stored privacy radius_m=%.1f exceeds new write limit %.1f m; preserving stored radius to avoid weakening protection.",
            radius_m,
            MAX_PRIVACY_RADIUS_M,
        )

    raw_lat = raw.get("home_lat")
    raw_lon = raw.get("home_lon")
    home_lat: float | None = None
    home_lon: float | None = None
    if raw_lat is not None or raw_lon is not None:
        lat_val = _parse_finite_float(raw_lat)
        lon_val = _parse_finite_float(raw_lon)
        if (
            lat_val is not None
            and lon_val is not None
            and -90.0 <= lat_val <= 90.0
            and -180.0 <= lon_val <= 180.0
        ):
            home_lat = lat_val
            home_lon = lon_val
        else:
            # Never log the values: they may be the user's real home location.
            logger.warning(
                "Invalid stored privacy home coordinates; falling back to track start/end masking."
            )

    return {
        "enabled": enabled,
        "home_lat": home_lat,
        "home_lon": home_lon,
        "radius_m": radius_m,
    }


def get_or_create_privacy_salt(conn: Any | None = None) -> str:
    """Return the server-local secret salt for privacy-zone obfuscation, creating or replacing empty values once."""
    if conn is None:
        with get_conn() as c:
            return get_or_create_privacy_salt(c)
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_salt'").fetchone()
    if row and row["value"]:
        return str(row["value"])
    salt = secrets.token_hex(32)
    conn.execute(
        """
        INSERT INTO app_settings(key, value) VALUES ('privacy_salt', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value WHERE app_settings.value = ''
        """,
        (salt,),
    )
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_salt'").fetchone()
    return str(row["value"]) if row and row["value"] else salt


def load_privacy_context(conn: Any | None = None) -> tuple[dict[str, Any], str | None]:
    """Load validated privacy settings together with the secret salt when privacy masking is enabled."""
    if conn is None:
        with get_conn() as c:
            return load_privacy_context(c)
    cfg = load_privacy_settings(conn)
    salt = get_or_create_privacy_salt(conn) if cfg.get("enabled") else None
    return cfg, salt


def mask_track_payload(
    pts: list[dict[str, Any]],
    snapped: list[dict[str, Any]] | None,
    wpts: list[dict[str, Any]],
    privacy_cfg: dict[str, Any],
    apply_privacy: bool | None,
    *,
    seed_id: str,
    privacy_salt: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Apply consistent privacy-zone masking shared by activities, segment stats, and planned route tracks."""
    privacy_enabled = bool(privacy_cfg.get("enabled"))
    if not (privacy_enabled and (apply_privacy is not False)):
        return pts, snapped, wpts
    if not privacy_salt:
        raise ValueError("Privacy zone salt is required when privacy masking is enabled.")
    base_r_m = float(privacy_cfg.get("radius_m", DEFAULT_PRIVACY_RADIUS_M))
    home_lat = privacy_cfg.get("home_lat")
    home_lon = privacy_cfg.get("home_lon")
    raw_anchors = privacy_anchors(pts, home_lat, home_lon)
    anchors, r_m = resolve_privacy_zone(
        raw_anchors,
        base_r_m,
        seed_id=seed_id,
        salt=privacy_salt,
    )
    masked_pts = rezero_track_distances(apply_privacy_mask(pts, home_lat, home_lon, r_m, anchors=anchors))
    masked_snapped = (
        rezero_track_distances(apply_privacy_mask(snapped, home_lat, home_lon, r_m, anchors=anchors))
        if snapped
        else None
    )
    masked_wpts = apply_privacy_mask(wpts, home_lat, home_lon, r_m, anchors=anchors)
    return masked_pts, masked_snapped, masked_wpts
