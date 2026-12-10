from __future__ import annotations

import json
import secrets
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


def get_or_create_privacy_salt(conn: Any | None = None) -> str:
    """Return the server-local secret salt for privacy-zone obfuscation, creating it once on first use."""
    if conn is None:
        with get_conn() as c:
            return get_or_create_privacy_salt(c)
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_salt'").fetchone()
    if row and row["value"]:
        return str(row["value"])
    salt = secrets.token_hex(32)
    conn.execute(
        "INSERT OR IGNORE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
        (salt,),
    )
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_salt'").fetchone()
    return str(row["value"]) if row and row["value"] else salt
