from __future__ import annotations

import json
from typing import Any

from ..db import get_conn

DEFAULT_PRIVACY_RADIUS_M = 300.0


def load_privacy_settings(conn: Any | None = None) -> dict[str, Any]:
    """Load privacy zone settings with canonical defaults from app_settings."""
    if conn is None:
        with get_conn() as c:
            return load_privacy_settings(c)
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_settings'").fetchone()
    raw = json.loads(row["value"]) if row else {}
    return {
        "enabled": bool(raw.get("enabled", False)),
        "home_lat": raw.get("home_lat"),
        "home_lon": raw.get("home_lon"),
        "radius_m": float(raw.get("radius_m", DEFAULT_PRIVACY_RADIUS_M)),
    }
