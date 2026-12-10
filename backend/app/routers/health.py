from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Query

from ..db import get_conn
from ..services.priority import get_source_priorities, merge_daily_health_rows, merge_sleep_rows
from ..services.sample_data import get_data_mode

router = APIRouter(prefix="/api/health", tags=["health"])


def _source_filter_sql(mode: str) -> str:
    return "source = 'demo'" if mode == "demo" else "source != 'demo'"


@router.get("/overview")
def get_overview(days: int = Query(default=30, ge=7, le=365)) -> dict[str, Any]:
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with get_conn() as conn:
        mode = get_data_mode(conn)
        src_clause = _source_filter_sql(mode)
        priorities = get_source_priorities(conn)
        raw_health = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM daily_health WHERE date >= ? AND {src_clause} ORDER BY date ASC",
                (cutoff,),
            ).fetchall()
        ]
        raw_sleep = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM sleep_records WHERE date >= ? AND {src_clause} ORDER BY date ASC",
                (cutoff,),
            ).fetchall()
        ]
        recent_activities = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT id, external_id, source, device_name, device_type, name, activity_type,
                       start_time, duration_sec, distance_m, elevation_gain_m, corrected_gain_m,
                       avg_speed_mps, avg_hr, has_gps, is_snapped, is_elevation_corrected,
                       elevation_provider, start_time_estimated, overlap_group_id, is_duplicate_hidden
                FROM activities
                WHERE COALESCE(is_duplicate_hidden, 0) = 0 AND {src_clause}
                ORDER BY start_time DESC
                LIMIT 8
                """
            ).fetchall()
        ]
        totals = conn.execute(
            f"""
            SELECT COUNT(*) AS count,
                   COALESCE(SUM(distance_m), 0) AS total_distance_m,
                   COALESCE(SUM(duration_sec), 0) AS total_duration_sec,
                   COALESCE(SUM(COALESCE(corrected_gain_m, elevation_gain_m)), 0) AS total_gain_m
            FROM activities
            WHERE COALESCE(is_duplicate_hidden, 0) = 0 AND {src_clause}
            """
        ).fetchone()

    exclude_demo = mode != "demo"
    health_asc = merge_daily_health_rows(raw_health, priorities, exclude_demo=exclude_demo)[-days:]
    sleep_asc = merge_sleep_rows(raw_sleep, priorities, exclude_demo=exclude_demo)[-days:]

    latest_health = health_asc[-1] if health_asc else None
    latest_sleep = next(
        (s for s in reversed(sleep_asc) if (s.get("duration_sec") or 0) > 0),
        sleep_asc[-1] if sleep_asc else None,
    )

    hrv_vals = [h["hrv_ms"] for h in health_asc if h.get("hrv_ms") is not None]
    rhr_vals = [h["resting_hr"] for h in health_asc if h.get("resting_hr") is not None]
    sleep_scores = [s["sleep_score"] for s in sleep_asc if s.get("sleep_score") is not None]

    return {
        "latest_health": latest_health,
        "latest_sleep": latest_sleep,
        "averages": {
            "hrv_ms": round(sum(hrv_vals) / len(hrv_vals), 1) if hrv_vals else None,
            "resting_hr": round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None,
            "sleep_score": round(sum(sleep_scores) / len(sleep_scores), 1) if sleep_scores else None,
        },
        "activity_totals": dict(totals) if totals else {},
        "health_series": health_asc,
        "sleep_series": sleep_asc,
        "recent_activities": recent_activities,
        "priorities": priorities,
    }


@router.get("/daily")
def get_daily_health(days: int = Query(default=30, ge=1, le=365)) -> list[dict[str, Any]]:
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with get_conn() as conn:
        mode = get_data_mode(conn)
        src_clause = _source_filter_sql(mode)
        priorities = get_source_priorities(conn)
        raw_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM daily_health WHERE date >= ? AND {src_clause} ORDER BY date ASC",
                (cutoff,),
            ).fetchall()
        ]
    return merge_daily_health_rows(raw_rows, priorities, exclude_demo=(mode != "demo"))[-days:]


@router.get("/sleep")
def get_sleep_records(days: int = Query(default=30, ge=1, le=365)) -> list[dict[str, Any]]:
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with get_conn() as conn:
        mode = get_data_mode(conn)
        src_clause = _source_filter_sql(mode)
        priorities = get_source_priorities(conn)
        raw_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM sleep_records WHERE date >= ? AND {src_clause} ORDER BY date ASC",
                (cutoff,),
            ).fetchall()
        ]
    return merge_sleep_rows(raw_rows, priorities, exclude_demo=(mode != "demo"))[-days:]


@router.get("/correlations")
def get_correlations(days: int = Query(default=30, ge=7, le=180)) -> list[dict[str, Any]]:
    """Join effective daily health, sleep, and deduplicated daily training load."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    with get_conn() as conn:
        mode = get_data_mode(conn)
        src_clause = _source_filter_sql(mode)
        priorities = get_source_priorities(conn)
        raw_health = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM daily_health WHERE date >= ? AND {src_clause} ORDER BY date ASC",
                (cutoff,),
            ).fetchall()
        ]
        raw_sleep = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM sleep_records WHERE date >= ? AND {src_clause} ORDER BY date ASC",
                (cutoff,),
            ).fetchall()
        ]
        act_rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT substr(start_time, 1, 10) AS act_date,
                       COALESCE(SUM(distance_m), 0) AS day_distance_m,
                       COALESCE(SUM(duration_sec), 0) AS day_duration_sec
                FROM activities
                WHERE COALESCE(is_duplicate_hidden, 0) = 0 AND {src_clause} AND substr(start_time, 1, 10) >= ?
                GROUP BY substr(start_time, 1, 10)
                """,
                (cutoff,),
            ).fetchall()
        ]

    exclude_demo = mode != "demo"
    health_by_date = {r["date"]: r for r in merge_daily_health_rows(raw_health, priorities, exclude_demo=exclude_demo)}
    sleep_by_date = {r["date"]: r for r in merge_sleep_rows(raw_sleep, priorities, exclude_demo=exclude_demo)}
    act_by_date = {r["act_date"]: r for r in act_rows}

    all_dates = sorted(set(health_by_date) | set(sleep_by_date))[-days:]
    out = []
    for d_str in all_dates:
        h = health_by_date.get(d_str, {})
        s = sleep_by_date.get(d_str, {})
        a = act_by_date.get(d_str, {})
        out.append({
            "date": d_str,
            "hrv_ms": h.get("hrv_ms"),
            "resting_hr": h.get("resting_hr"),
            "body_battery_high": h.get("body_battery_high"),
            "readiness_score": h.get("readiness_score") or s.get("readiness_score"),
            "temp_deviation_c": h.get("temp_deviation_c") or s.get("temp_deviation_c"),
            "stress_avg": h.get("stress_avg"),
            "steps": h.get("steps"),
            "sleep_duration_sec": s.get("duration_sec"),
            "deep_sec": s.get("deep_sec"),
            "rem_sec": s.get("rem_sec"),
            "sleep_score": s.get("sleep_score"),
            "training_distance_m": a.get("day_distance_m", 0),
            "training_duration_sec": a.get("day_duration_sec", 0),
        })
    return out
