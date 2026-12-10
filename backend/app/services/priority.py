from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

from ..db import get_conn
from ..errors import DomainError
from ..models import SourceId

logger = logging.getLogger(__name__)


def normalize_utc_iso(raw: Any, label: str = "activity") -> tuple[str, bool]:
    """Normalize a timestamp/datetime into UTC ISO-8601 (`+00:00`), flagging estimated fallbacks."""
    if isinstance(raw, (int, float)) and raw > 0:
        ts = float(raw) / 1000.0 if raw > 1e11 else float(raw)
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(), False
    if raw:
        s = str(raw).strip()
        if s:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
                return dt.isoformat(), False
            except ValueError:
                pass
    logger.warning("Mangler gyldig starttid for %s (%r) – bruker estimert nåtid.", label, raw)
    return datetime.now(timezone.utc).isoformat(), True

DEFAULT_PRIORITIES: dict[str, list[SourceId]] = {
    "sleep": ["oura", "garmin_api", "intervals", "demo"],
    "recovery": ["oura", "garmin_api", "intervals", "demo"],
    "body": ["withings", "garmin_api", "oura", "intervals", "demo"],
    "daily_activity": ["garmin_api", "oura", "intervals", "demo"],
    "activities": ["garmin_api", "intervals", "strava", "alpha_gpx", "manual_upload", "oura", "demo"],
}

DOMAIN_FIELDS: dict[str, tuple[str, ...]] = {
    "recovery": (
        "resting_hr",
        "min_hr",
        "max_hr",
        "hrv_ms",
        "hrv_status",
        "body_battery_high",
        "body_battery_low",
        "body_battery_charged",
        "body_battery_drained",
        "temp_deviation_c",
        "readiness_score",
        "resilience_level",
        "vascular_age",
    ),
    "body": (
        "weight_kg",
        "body_fat_pct",
        "muscle_mass_kg",
        "bmi",
        "bp_systolic",
        "bp_diastolic",
    ),
    "daily_activity": (
        "steps",
        "step_goal",
        "stress_avg",
        "stress_max",
        "spo2_avg",
        "respiration_avg",
        "calories_active",
        "calories_total",
        "hydration_ml",
        "vo2_max",
        "fitness_age",
    ),
}


def get_source_priorities(conn: sqlite3.Connection | None = None) -> dict[str, list[str]]:
    def _read(c: sqlite3.Connection) -> dict[str, list[str]]:
        row = c.execute("SELECT value FROM app_settings WHERE key = 'source_priorities'").fetchone()
        if not row:
            return {k: list(v) for k, v in DEFAULT_PRIORITIES.items()}
        try:
            saved = json.loads(row["value"])
        except Exception as exc:
            logger.warning("Invalid source_priorities JSON in app_settings; falling back to defaults: %s", exc)
            return {k: list(v) for k, v in DEFAULT_PRIORITIES.items()}
        merged: dict[str, list[str]] = {}
        for domain, default_order in DEFAULT_PRIORITIES.items():
            custom = saved.get(domain)
            if isinstance(custom, list):
                # Keep valid entries + append any new defaults missing from saved order
                seen = [s for s in custom if isinstance(s, str)]
                for s in default_order:
                    if s not in seen:
                        seen.append(s)
                merged[domain] = seen
            else:
                merged[domain] = list(default_order)
        return merged

    if conn is not None:
        return _read(conn)
    with get_conn() as c:
        return _read(c)


def save_source_priorities(priorities: dict[str, list[str]]) -> dict[str, list[str]]:
    normalized: dict[str, list[str]] = {}
    for domain, default_order in DEFAULT_PRIORITIES.items():
        incoming = priorities.get(domain) or []
        seen = [s for s in incoming if isinstance(s, str)]
        for s in default_order:
            if s not in seen:
                seen.append(s)
        normalized[domain] = seen

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES ('source_priorities', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(normalized),),
        )
        detect_and_resolve_overlaps(conn, normalized)
    return normalized


def _rank(source: str, order: list[str]) -> int:
    try:
        return order.index(source)
    except ValueError:
        return len(order) + 1


def _filter_demo_candidates(candidates: list[dict[str, Any]], exclude_demo: bool) -> list[dict[str, Any]]:
    """Exclude synthetic demo rows in personal mode or whenever real non-demo data exists for that day."""
    non_demo = [c for c in candidates if c.get("source") != "demo"]
    if exclude_demo or non_demo:
        return non_demo
    return candidates


def merge_daily_health_rows(
    raw_rows: list[dict[str, Any]],
    priorities: dict[str, list[str]],
    exclude_demo: bool = False,
) -> list[dict[str, Any]]:
    """Collapse multi-source daily_health rows into one effective row per date using domain priority."""
    by_date: dict[str, list[dict[str, Any]]] = {}
    for row in raw_rows:
        by_date.setdefault(row["date"], []).append(row)

    merged_list: list[dict[str, Any]] = []
    for d_str in sorted(by_date.keys()):
        candidates = _filter_demo_candidates(by_date[d_str], exclude_demo)
        if not candidates:
            continue
        out: dict[str, Any] = {
            "date": d_str,
            "steps": None,
            "step_goal": None,
            "available_sources": sorted({c["source"] for c in candidates}),
            "sources_used": {},
            "field_sources": {},
            "tags": [],
        }
        tags_seen: set[str] = set()
        for c in candidates:
            try:
                t_list = json.loads(c.get("tags_json") or "[]")
                for tag in t_list:
                    if isinstance(tag, str) and tag not in tags_seen:
                        tags_seen.add(tag)
                        out["tags"].append(tag)
            except Exception:
                pass

        for domain, fields in DOMAIN_FIELDS.items():
            order = priorities.get(domain, DEFAULT_PRIORITIES[domain])
            ordered_candidates = sorted(candidates, key=lambda r: _rank(r["source"], order))
            for field in fields:
                chosen_val = None
                chosen_source = None
                fallback_zero_source = None
                for cand in ordered_candidates:
                    val = cand.get(field)
                    if val is None:
                        continue
                    # Treat 0 steps as valid only if no other source reports > 0 steps
                    if field == "steps" and val == 0:
                        if fallback_zero_source is None:
                            fallback_zero_source = cand["source"]
                        continue
                    chosen_val = val
                    chosen_source = cand["source"]
                    break
                if chosen_val is not None:
                    out[field] = chosen_val
                    if chosen_source is not None:
                        out["sources_used"].setdefault(domain, chosen_source)
                        out["field_sources"][field] = chosen_source
                elif field == "steps" and fallback_zero_source is not None:
                    out[field] = 0
                    out["sources_used"].setdefault(domain, fallback_zero_source)
                    out["field_sources"][field] = fallback_zero_source
                else:
                    out[field] = None

        out["source"] = out["sources_used"].get("daily_activity") or out["sources_used"].get("recovery") or candidates[0]["source"]
        merged_list.append(out)
    return merged_list


def merge_sleep_rows(
    raw_rows: list[dict[str, Any]],
    priorities: dict[str, list[str]],
    exclude_demo: bool = False,
) -> list[dict[str, Any]]:
    """Pick the winning sleep record per date by sleep priority while exposing available sources."""
    order = priorities.get("sleep", DEFAULT_PRIORITIES["sleep"])
    by_date: dict[str, list[dict[str, Any]]] = {}
    for row in raw_rows:
        by_date.setdefault(row["date"], []).append(row)

    result: list[dict[str, Any]] = []
    for d_str in sorted(by_date.keys()):
        candidates = _filter_demo_candidates(by_date[d_str], exclude_demo)
        if not candidates:
            continue
        # Prefer records with actual sleep duration > 0, sorted by priority
        ordered = sorted(
            candidates,
            key=lambda r: (0 if (r.get("duration_sec") or 0) > 0 else 1, _rank(r["source"], order)),
        )
        winner = dict(ordered[0])
        try:
            winner["stages"] = json.loads(winner.pop("stages_json", "[]") or "[]")
        except Exception:
            winner["stages"] = []
        try:
            winner["tags"] = json.loads(winner.pop("tags_json", "[]") or "[]")
        except Exception:
            winner["tags"] = []
        # Enrich missing score/HRV/temp from secondary sources if missing on winner
        for extra_field in ("avg_hrv", "temp_deviation_c", "readiness_score", "sleep_score"):
            if winner.get(extra_field) is None:
                for cand in ordered[1:]:
                    if cand.get(extra_field) is not None:
                        winner[extra_field] = cand[extra_field]
                        break
        winner["available_sources"] = sorted({c["source"] for c in candidates})
        result.append(winner)
    return result


def _parse_dt(iso_str: str) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def detect_and_resolve_overlaps(
    conn: sqlite3.Connection,
    priorities: dict[str, list[str]] | None = None,
) -> int:
    """
    Detect concurrent activities across sources (e.g. Garmin Watch + Oura + Strava + Alpha)
    and mark lower-priority duplicates hidden while preserving them for inspection or merging.
    Returns count of overlapping groups found.
    """
    prio = priorities or get_source_priorities(conn)
    act_order = prio.get("activities", DEFAULT_PRIORITIES["activities"])

    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, source, device_type, start_time, start_time_estimated, duration_sec, has_gps, merged_from_ids_json, user_promoted_at
            FROM activities
            ORDER BY start_time ASC, id ASC
            """
        ).fetchall()
    ]

    # Reset overlap flags cleanly before recalculating (except activities explicitly merged away)
    merged_away_ids: set[int] = set()
    for r in rows:
        try:
            for mid in json.loads(r.get("merged_from_ids_json") or "[]"):
                merged_away_ids.add(int(mid))
        except Exception:
            pass

    conn.execute("UPDATE activities SET overlap_group_id = NULL, is_duplicate_hidden = 0")
    for mid in merged_away_ids:
        conn.execute("UPDATE activities SET is_duplicate_hidden = 1 WHERE id = ?", (mid,))

    active_rows = [r for r in rows if r["id"] not in merged_away_ids]
    parsed: list[tuple[dict[str, Any], datetime, float]] = []
    for r in active_rows:
        if r.get("start_time_estimated"):
            continue
        dt = _parse_dt(r["start_time"])
        if dt is not None:
            dur = max(float(r.get("duration_sec") or 60.0), 60.0)
            parsed.append((r, dt, dur))

    # Build connected components of time-overlapping activities separately for demo vs personal data
    groups: list[list[dict[str, Any]]] = []
    for is_demo_partition in (True, False):
        bucket = [item for item in parsed if (item[0].get("source") == "demo") == is_demo_partition]
        n = len(bucket)
        visited = [False] * n
        for i in range(n):
            if visited[i]:
                continue
            comp = [bucket[i][0]]
            visited[i] = True
            queue = [i]
            while queue:
                u = queue.pop()
                ru, dt_u, dur_u = bucket[u]
                end_u = dt_u.timestamp() + dur_u
                start_u = dt_u.timestamp()
                for v in range(n):
                    if visited[v]:
                        continue
                    rv, dt_v, dur_v = bucket[v]
                    if rv["source"] == ru["source"] and rv["device_type"] == ru["device_type"]:
                        continue
                    start_v = dt_v.timestamp()
                    end_v = start_v + dur_v
                    overlap_sec = max(0.0, min(end_u, end_v) - max(start_u, start_v))
                    min_dur = min(dur_u, dur_v)
                    if abs(start_u - start_v) <= 900 and (overlap_sec / min_dur >= 0.45 or abs(start_u - start_v) <= 300):
                        visited[v] = True
                        comp.append(rv)
                        queue.append(v)
            if len(comp) > 1:
                groups.append(comp)

    def _win_key(r: dict[str, Any]) -> tuple[int, float, int, int, int]:
        prom_ts = 0.0
        has_prom = 1
        if r.get("user_promoted_at"):
            has_prom = 0
            p_dt = _parse_dt(str(r["user_promoted_at"]))
            prom_ts = -p_dt.timestamp() if p_dt is not None else 0.0
        return (has_prom, prom_ts, _rank(r["source"], act_order), 0 if r["has_gps"] else 1, r["id"])

    for g_idx, comp in enumerate(groups, start=1):
        group_id = f"ov_{g_idx}_{comp[0]['id']}"
        ordered = sorted(comp, key=_win_key)
        winner_id = ordered[0]["id"]
        for r in comp:
            conn.execute(
                "UPDATE activities SET overlap_group_id = ?, is_duplicate_hidden = ? WHERE id = ?",
                (group_id, 0 if r["id"] == winner_id else 1, r["id"]),
            )
    return len(groups)


def merge_activities_tracks(conn: sqlite3.Connection, primary_id: int, secondary_id: int) -> dict[str, Any]:
    """Attach tracks/waypoints from a concurrent activity (e.g. Alpha dog collars) onto primary_id."""
    if primary_id == secondary_id:
        raise DomainError("SELF_MERGE_NOT_ALLOWED", "Cannot merge an activity with itself.")

    prim = conn.execute("SELECT * FROM activities WHERE id = ?", (primary_id,)).fetchone()
    sec = conn.execute("SELECT * FROM activities WHERE id = ?", (secondary_id,)).fetchone()
    if not prim or not sec:
        raise LookupError("Activity not found")

    try:
        merged_ids = [int(x) for x in json.loads(prim["merged_from_ids_json"] or "[]")]
    except Exception:
        merged_ids = []

    if secondary_id in merged_ids:
        conn.execute("UPDATE activities SET is_duplicate_hidden = 1 WHERE id = ?", (secondary_id,))
        return {"primary_id": primary_id, "secondary_id": secondary_id, "tracks_copied": 0, "already_merged": True}

    try:
        sec_merged_ids = [int(x) for x in json.loads(sec["merged_from_ids_json"] or "[]")]
    except Exception:
        sec_merged_ids = []

    if primary_id in sec_merged_ids:
        raise DomainError(
            "MERGE_CYCLE",
            "Cannot merge these activities because the target activity is already merged into the source activity.",
        )

    other_merges = conn.execute(
        "SELECT id, merged_from_ids_json FROM activities WHERE merged_from_ids_json IS NOT NULL AND merged_from_ids_json != '[]'"
    ).fetchall()
    for row in other_merges:
        try:
            ids = [int(x) for x in json.loads(row["merged_from_ids_json"] or "[]")]
        except Exception:
            continue
        if primary_id in ids:
            raise DomainError(
                "MERGE_CYCLE",
                "Cannot merge into an activity that has already been merged into another activity.",
            )

    sec_tracks = conn.execute(
        "SELECT * FROM activity_tracks WHERE activity_id = ? ORDER BY (merged_from_activity_id IS NOT NULL) ASC, id ASC",
        (secondary_id,),
    ).fetchall()
    copied = 0
    for tr in sec_tracks:
        conn.execute(
            """
            INSERT INTO activity_tracks (
                activity_id, track_name, track_role, color, points_json, snapped_points_json, waypoints_json, stats_json, merged_from_activity_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                primary_id,
                tr["track_name"],
                tr["track_role"],
                tr["color"],
                tr["points_json"],
                tr["snapped_points_json"],
                tr["waypoints_json"],
                tr["stats_json"],
                secondary_id,
            ),
        )
        copied += 1

    merged_ids.append(secondary_id)

    conn.execute(
        "UPDATE activities SET merged_from_ids_json = ?, has_gps = 1, is_duplicate_hidden = 0 WHERE id = ?",
        (json.dumps(merged_ids), primary_id),
    )
    conn.execute(
        "UPDATE activities SET is_duplicate_hidden = 1 WHERE id = ?",
        (secondary_id,),
    )
    return {"primary_id": primary_id, "secondary_id": secondary_id, "tracks_copied": copied}
