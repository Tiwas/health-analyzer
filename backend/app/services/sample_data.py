from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..config import settings
from ..db import get_conn, replace_own_activity_tracks, upsert_activity
from ..errors import DomainError, structured_msg
from .geo import compute_elevation_stats, haversine_m

DEMO_ROUTE_NAME = "Eksempelrute: Frognerseteren – Kobberhaughytta"
DEMO_ROUTE_COORDS = [
    [10.6675, 59.9882, 435],
    [10.6650, 59.9958, 468],
    [10.6612, 60.0031, 495],
    [10.6545, 60.0102, 442],
    [10.6480, 60.0175, 420],
]


def _generate_synthetic_track(
    waypoints_latlon: list[tuple[float, float, float]],
    start_dt: datetime,
    avg_speed_mps: float,
    hr_base: int | None,
    wobble_m: float = 0.00018,
    pts_per_leg: int = 18,
    seed_offset: float = 0.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build a realistic GPS track with elevation noise, varying speed, and HR."""
    points: list[dict[str, Any]] = []
    cum_dist = 0.0
    cur_t = start_dt

    for leg in range(len(waypoints_latlon) - 1):
        lat0, lon0, ele0 = waypoints_latlon[leg]
        lat1, lon1, ele1 = waypoints_latlon[leg + 1]
        steps = pts_per_leg if leg < len(waypoints_latlon) - 2 else pts_per_leg + 1
        for k in range(steps):
            t = k / pts_per_leg
            wave = math.sin((leg * pts_per_leg + k + seed_offset) * 0.65)
            lat = lat0 + (lat1 - lat0) * t + wobble_m * wave * math.sin(t * math.pi)
            lon = lon0 + (lon1 - lon0) * t + wobble_m * math.cos((leg * pts_per_leg + k) * 0.45) * math.sin(t * math.pi)

            # Intentional slight GPS elevation drift vs true terrain (so Elevation Correction shows real improvement!)
            ele_true = ele0 + (ele1 - ele0) * t + 8.0 * math.sin(t * math.pi)
            ele_raw = ele_true + 14.0 * math.sin((leg + k) * 0.35 + seed_offset) - 9.0

            if points:
                prev = points[-1]
                d = haversine_m(prev["lat"], prev["lon"], lat, lon)
                cum_dist += d
                slope = (ele_true - (prev["ele_corrected"] or ele_true)) / max(d, 1.0)
                spd = max(0.7, avg_speed_mps * (1.0 - 1.6 * slope + 0.18 * wave))
                dt_s = d / spd
                cur_t = cur_t + timedelta(seconds=dt_s)
                grade = round(slope * 100.0, 1)
            else:
                spd = avg_speed_mps
                grade = 0.0

            hr = None
            if hr_base is not None:
                hr = int(max(95, min(192, hr_base + 14 * math.sin((leg + k) * 0.28) + max(-8, min(18, grade * 1.1)))))

            points.append({
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "ele_raw": round(ele_raw, 1),
                "ele_corrected": round(ele_true, 1),
                "time": cur_t.isoformat(),
                "speed_mps": round(spd, 2),
                "hr": hr,
                "cadence": 168 if hr_base and avg_speed_mps > 2.6 else None,
                "power": int(230 + 30 * math.sin(k * 0.4)) if avg_speed_mps > 4.5 else None,
                "dist_m": round(cum_dist, 1),
                "grade_pct": grade,
            })

    total_sec = (cur_t - start_dt).total_seconds()
    speeds = [p["speed_mps"] for p in points if p.get("speed_mps")]
    hrs = [p["hr"] for p in points if p.get("hr")]
    gain_raw, loss_raw = compute_elevation_stats([p["ele_raw"] for p in points])
    gain_corr, loss_corr = compute_elevation_stats([p["ele_corrected"] for p in points])

    stats = {
        "distance_m": round(cum_dist, 1),
        "duration_sec": round(total_sec, 1),
        "moving_duration_sec": round(total_sec * 0.96, 1),
        "elevation_gain_m": gain_raw,
        "elevation_loss_m": loss_raw,
        "corrected_gain_m": gain_corr,
        "corrected_loss_m": loss_corr,
        "avg_speed_mps": round(cum_dist / total_sec, 2) if total_sec else avg_speed_mps,
        "max_speed_mps": round(max(speeds) if speeds else avg_speed_mps, 2),
        "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
        "max_hr": max(hrs) if hrs else None,
    }
    return points, stats


def has_demo_data(conn: Any | None = None) -> bool:
    if conn is not None:
        for tbl in ("activities", "daily_health", "sleep_records"):
            row = conn.execute(f"SELECT 1 FROM {tbl} WHERE source = 'demo' LIMIT 1").fetchone()
            if row:
                return True
        return False
    with get_conn() as c:
        return has_demo_data(c)


def _has_personal_data(conn: Any) -> bool:
    for tbl in ("activities", "daily_health", "sleep_records"):
        row = conn.execute(f"SELECT 1 FROM {tbl} WHERE source != 'demo' LIMIT 1").fetchone()
        if row:
            return True
    return False


def get_data_mode(conn: Any | None = None) -> str:
    """Return active data mode ('demo' or 'personal'), keeping demo and personal data cleanly separated."""
    if conn is not None:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'data_mode'").fetchone()
        demo_present = has_demo_data(conn)
        if row and row["value"] in ("demo", "personal"):
            if row["value"] == "demo" and not demo_present:
                return "personal"
            return row["value"]
        if _has_personal_data(conn):
            return "personal"
        return "demo" if demo_present else "personal"
    with get_conn() as c:
        return get_data_mode(c)


def auto_switch_personal_notice() -> dict[str, Any]:
    return structured_msg(
        "AUTO_SWITCHED_TO_PERSONAL_MODE",
        "Switched to personal data mode so your imported data is visible. Demo data is hidden and can be re-enabled in Settings.",
    )


def ensure_personal_mode_on_write(conn: Any) -> bool:
    """Switch active mode from 'demo' to 'personal' on first personal write unless user manually toggled mode."""
    user_set = conn.execute("SELECT value FROM app_settings WHERE key = 'data_mode_user_set'").fetchone()
    if user_set and user_set["value"] == "1":
        return False
    if get_data_mode(conn) != "demo":
        return False
    conn.execute(
        "INSERT INTO app_settings(key, value) VALUES ('data_mode', 'personal') "
        "ON CONFLICT(key) DO UPDATE SET value = 'personal'"
    )
    return True


def set_data_mode(mode: str) -> dict[str, Any]:
    """Explicitly switch between 'demo' and 'personal' views without deleting personal records."""
    if mode not in ("demo", "personal"):
        raise DomainError(
            "INVALID_DATA_MODE",
            f"Unsupported data mode: {mode}.",
            status_code=400,
            mode=mode,
        )
    if mode == "demo":
        if not has_demo_data():
            seed_demo_data_if_empty(force=True)
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES ('data_mode', 'demo') "
                "ON CONFLICT(key) DO UPDATE SET value = 'demo'"
            )
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES ('data_mode_user_set', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = '1'"
            )
    else:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES ('data_mode', 'personal') "
                "ON CONFLICT(key) DO UPDATE SET value = 'personal'"
            )
            conn.execute(
                "INSERT INTO app_settings(key, value) VALUES ('data_mode_user_set', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = '1'"
            )
    with get_conn() as conn:
        return {"data_mode": get_data_mode(conn), "has_demo_data": has_demo_data(conn)}


def clear_demo_data() -> dict[str, int]:
    """Remove only synthetic demo rows, remember dismissal, and switch to personal mode."""
    with get_conn() as conn:
        c_act = conn.execute("DELETE FROM activities WHERE source = 'demo'").rowcount
        c_health = conn.execute("DELETE FROM daily_health WHERE source = 'demo'").rowcount
        c_sleep = conn.execute("DELETE FROM sleep_records WHERE source = 'demo'").rowcount
        c_routes = conn.execute("DELETE FROM planned_routes WHERE is_demo = 1").rowcount
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES ('demo_dismissed', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = '1'"
        )
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES ('data_mode', 'personal') "
            "ON CONFLICT(key) DO UPDATE SET value = 'personal'"
        )
    return {
        "activities_removed": c_act,
        "health_removed": c_health,
        "sleep_removed": c_sleep,
        "routes_removed": c_routes,
    }


def seed_demo_data_if_empty(force: bool = False) -> bool:
    """Populate anonymized Norwegian sample data when database has no records."""
    with get_conn() as conn:
        if not force:
            dismissed = conn.execute("SELECT value FROM app_settings WHERE key = 'demo_dismissed'").fetchone()
            key_row = conn.execute("SELECT value FROM app_settings WHERE key = 'garmin_api_key'").fetchone()
            if (dismissed and dismissed["value"] == "1") or (key_row and key_row["value"]) or settings.garmin_personal_api_key.strip():
                return False
            cnt = conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
            h_cnt = conn.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0]
            if cnt > 0 or h_cnt > 0:
                return False
        else:
            conn.execute("DELETE FROM activities WHERE source = 'demo'")
            conn.execute("DELETE FROM daily_health WHERE source = 'demo'")
            conn.execute("DELETE FROM sleep_records WHERE source = 'demo'")
            conn.execute("DELETE FROM planned_routes WHERE is_demo = 1")
            conn.execute("DELETE FROM app_settings WHERE key = 'demo_dismissed'")

        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES ('data_mode', 'demo') "
            "ON CONFLICT(key) DO UPDATE SET value = 'demo'"
        )

        today = date.today()
        # 1. 30 days of realistic health & sleep metrics
        for offset in range(29, -1, -1):
            d = today - timedelta(days=offset)
            d_str = d.isoformat()
            wave = math.sin(offset * 0.45)
            hard_day = offset in (2, 6, 11, 16, 21, 26)
            steps = int(14200 + 3800 * wave) if hard_day else int(8900 + 2100 * math.cos(offset * 0.6))
            rhr = int(49 + (3 if hard_day else 0) - round(wave * 2))
            hrv = round(64 + 9 * math.cos(offset * 0.4) - (8 if offset in (1, 5, 10) else 0), 1)
            hrv_status = "BALANCED" if hrv >= 56 else "LOW"
            bb_high = int(min(100, max(58, 86 + 10 * math.cos(offset * 0.5) - (14 if offset in (1, 5) else 0))))
            bb_low = int(max(12, bb_high - (52 if hard_day else 38)))
            stress_avg = int(34 if hard_day else 22 + 6 * abs(wave))

            conn.execute(
                """
                INSERT INTO daily_health (
                    date, steps, step_goal, resting_hr, min_hr, max_hr, hrv_ms, hrv_status,
                    body_battery_high, body_battery_low, body_battery_charged, body_battery_drained,
                    stress_avg, stress_max, spo2_avg, respiration_avg, calories_active, calories_total,
                    hydration_ml, weight_kg, body_fat_pct, bp_systolic, bp_diastolic,
                    temp_deviation_c, readiness_score, resilience_level, vascular_age,
                    vo2_max, fitness_age, source
                ) VALUES (?, ?, 10000, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 29, 'demo')
                """,
                (
                    d_str,
                    steps,
                    rhr,
                    rhr - 4,
                    179 if hard_day else 132,
                    hrv,
                    hrv_status,
                    bb_high,
                    bb_low,
                    int(bb_high - bb_low + 8),
                    int(bb_high - bb_low),
                    stress_avg,
                    min(96, stress_avg + 38),
                    round(96.8 + 0.8 * wave, 1),
                    round(14.2 + 0.6 * wave, 1),
                    780 if hard_day else 360,
                    2680 if hard_day else 2190,
                    2400 if hard_day else 1950,
                    round(76.4 - (29 - offset) * 0.02, 1),
                    round(15.2 - (29 - offset) * 0.01, 1),
                    int(118 + round(3 * wave)),
                    int(76 + round(2 * wave)),
                    round(0.15 * math.sin(offset * 0.6), 2),
                    int(min(96, max(58, 82 + 10 * math.cos(offset * 0.5)))),
                    "STRONG" if hrv >= 60 else "SOLID",
                    28,
                    round(54.2 + (29 - offset) * 0.03, 1),
                ),
            )

            dur_sec = int((7.6 + 0.7 * math.cos(offset * 0.5) - (0.9 if offset in (1, 10) else 0)) * 3600)
            deep_sec = int(dur_sec * (0.21 + 0.03 * math.sin(offset)))
            rem_sec = int(dur_sec * (0.23 + 0.02 * math.cos(offset)))
            awake_sec = int(dur_sec * 0.04)
            light_sec = max(0, dur_sec - deep_sec - rem_sec - awake_sec)
            score = int(min(97, max(54, 78 + 12 * math.cos(offset * 0.5) - (13 if offset in (1, 10) else 0))))
            sleep_start = datetime.combine(d - timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=22, minutes=45)
            sleep_end = sleep_start + timedelta(seconds=dur_sec + awake_sec)

            conn.execute(
                """
                INSERT INTO sleep_records (
                    date, sleep_start, sleep_end, duration_sec, deep_sec, light_sec, rem_sec,
                    awake_sec, sleep_score, sleep_quality, avg_hr, avg_hrv, avg_spo2,
                    avg_respiration, restless_moments, stages_json, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 'demo')
                """,
                (
                    d_str,
                    sleep_start.isoformat(),
                    sleep_end.isoformat(),
                    dur_sec,
                    deep_sec,
                    light_sec,
                    rem_sec,
                    awake_sec,
                    score,
                    "GOOD" if score >= 75 else "FAIR",
                    rhr + 2,
                    hrv,
                    round(96.5 + 0.7 * wave, 1),
                    round(13.8 + 0.5 * wave, 1),
                    int(14 + 6 * abs(wave)),
                ),
            )

        # 2. Sample Watch & Alpha Activities
        # Activity A: Nordmarka Trail Run (Fenix 8, Oslo)
        dt_run = datetime.now(timezone.utc) - timedelta(days=2, hours=8)
        pts_run, st_run = _generate_synthetic_track(
            [
                (59.9665, 10.7252, 165),  # Sognsvann
                (59.9785, 10.7215, 225),
                (59.9922, 10.7130, 315),  # Ullevålseter
                (60.0048, 10.6980, 412),  # Skjennungen
                (59.9940, 10.6865, 345),
                (59.9760, 10.7030, 210),
                (59.9665, 10.7252, 165),
            ],
            dt_run,
            avg_speed_mps=3.25,
            hr_base=156,
            wobble_m=0.00022,
        )
        run_id = upsert_activity(
            conn,
            external_id="demo_nordmarka_run",
            source="demo",
            device_name="Garmin Fenix 8",
            device_type="watch",
            name="Stiløping Nordmarka – Skjennungen",
            activity_type="trail_running",
            start_time=dt_run.isoformat(),
            duration_sec=st_run["duration_sec"],
            moving_duration_sec=st_run["moving_duration_sec"],
            distance_m=st_run["distance_m"],
            elevation_gain_m=st_run["elevation_gain_m"],
            elevation_loss_m=st_run["elevation_loss_m"],
            corrected_gain_m=st_run["corrected_gain_m"],
            corrected_loss_m=st_run["corrected_loss_m"],
            avg_speed_mps=st_run["avg_speed_mps"],
            max_speed_mps=st_run["max_speed_mps"],
            avg_hr=st_run["avg_hr"],
            max_hr=st_run["max_hr"],
            calories=745,
            avg_cadence=172,
            training_effect_aerobic=3.8,
            training_effect_anaerobic=1.4,
            has_gps=True,
            is_elevation_corrected=True,
        )
        replace_own_activity_tracks(
            conn,
            run_id,
            [{"track_name": "Stiløping Nordmarka", "track_role": "primary", "color": "#22c55e", "points": pts_run, "waypoints": [], "stats": st_run}],
        )

        # Activity B: Garmin Alpha 300i Multi-Track (Handler + Dog 1 + Dog 2, Øyerfjellet)
        dt_alpha = datetime.now(timezone.utc) - timedelta(days=4, hours=6)
        handler_pts, handler_st = _generate_synthetic_track(
            [
                (61.2610, 10.5560, 860),
                (61.2685, 10.5690, 915),
                (61.2775, 10.5810, 965),
                (61.2810, 10.5620, 940),
                (61.2705, 10.5495, 895),
                (61.2610, 10.5560, 860),
            ],
            dt_alpha,
            avg_speed_mps=1.35,
            hr_base=118,
            wobble_m=0.00025,
            pts_per_leg=20,
        )
        dog1_pts, dog1_st = _generate_synthetic_track(
            [
                (61.2610, 10.5560, 860),
                (61.2715, 10.5820, 945),
                (61.2845, 10.5940, 1010),
                (61.2890, 10.5730, 975),
                (61.2790, 10.5410, 920),
                (61.2670, 10.5430, 880),
                (61.2610, 10.5560, 860),
            ],
            dt_alpha,
            avg_speed_mps=3.9,
            hr_base=None,
            wobble_m=0.00095,
            pts_per_leg=24,
            seed_offset=1.7,
        )
        dog2_pts, dog2_st = _generate_synthetic_track(
            [
                (61.2610, 10.5560, 860),
                (61.2645, 10.5750, 905),
                (61.2740, 10.5960, 985),
                (61.2815, 10.5825, 970),
                (61.2735, 10.5580, 915),
                (61.2610, 10.5560, 860),
            ],
            dt_alpha,
            avg_speed_mps=3.45,
            hr_base=None,
            wobble_m=0.0008,
            pts_per_leg=22,
            seed_offset=3.4,
        )
        alpha_wpts = [
            {"lat": 61.2610, "lon": 10.5560, "ele": 860, "name": "Slipp / Parkering", "symbol": "flag"},
            {"lat": 61.2845, "lon": 10.5940, "ele": 1010, "name": "Birk – Stand (rype)", "symbol": "dog"},
            {"lat": 61.2775, "lon": 10.5810, "ele": 965, "name": "Reis / Avanse", "symbol": "pin"},
            {"lat": 61.2815, "lon": 10.5825, "ele": 970, "name": "Kira – Sekundering", "symbol": "dog"},
        ]
        alpha_id = upsert_activity(
            conn,
            external_id="demo_alpha_oyerfjellet",
            source="demo",
            device_name="Garmin Alpha 300i",
            device_type="alpha",
            name="Øyerfjellet – Fører & 2 hunder (T20/TT15)",
            activity_type="hunting_dog_track",
            start_time=dt_alpha.isoformat(),
            duration_sec=handler_st["duration_sec"],
            moving_duration_sec=handler_st["moving_duration_sec"],
            distance_m=handler_st["distance_m"],
            elevation_gain_m=handler_st["elevation_gain_m"],
            elevation_loss_m=handler_st["elevation_loss_m"],
            corrected_gain_m=handler_st["corrected_gain_m"],
            corrected_loss_m=handler_st["corrected_loss_m"],
            avg_speed_mps=handler_st["avg_speed_mps"],
            max_speed_mps=handler_st["max_speed_mps"],
            avg_hr=handler_st["avg_hr"],
            max_hr=handler_st["max_hr"],
            calories=620,
            has_gps=True,
            is_elevation_corrected=True,
        )
        replace_own_activity_tracks(
            conn,
            alpha_id,
            [
                {"track_name": "Fører (Alpha 300i)", "track_role": "handler", "color": "#22c55e", "points": handler_pts, "waypoints": alpha_wpts, "stats": handler_st},
                {"track_name": "Birk (T20 halsbånd)", "track_role": "dog", "color": "#f97316", "points": dog1_pts, "waypoints": [], "stats": dog1_st},
                {"track_name": "Kira (TT15 halsbånd)", "track_role": "dog", "color": "#38bdf8", "points": dog2_pts, "waypoints": [], "stats": dog2_st},
            ],
        )

        # Activity C: Besseggen Mountain Hike (Epix Pro)
        dt_hike = datetime.now(timezone.utc) - timedelta(days=7, hours=5)
        pts_hike, st_hike = _generate_synthetic_track(
            [
                (61.4910, 8.8130, 995),   # Gjendesheim
                (61.4995, 8.7950, 1280),
                (61.5050, 8.7715, 1743),  # Veslefjellet
                (61.4980, 8.7495, 1375),  # Bandet / Eggen
                (61.4865, 8.7180, 1340),  # Memurubu-siden
                (61.4830, 8.6980, 1005),  # Memurubu
            ],
            dt_hike,
            avg_speed_mps=1.45,
            hr_base=134,
            wobble_m=0.00016,
            pts_per_leg=22,
        )
        hike_id = upsert_activity(
            conn,
            external_id="demo_besseggen_hike",
            source="demo",
            device_name="Garmin Epix Pro",
            device_type="watch",
            name="Fjelltur over Besseggen",
            activity_type="hiking",
            start_time=dt_hike.isoformat(),
            duration_sec=st_hike["duration_sec"],
            moving_duration_sec=st_hike["moving_duration_sec"],
            distance_m=st_hike["distance_m"],
            elevation_gain_m=st_hike["elevation_gain_m"],
            elevation_loss_m=st_hike["elevation_loss_m"],
            corrected_gain_m=st_hike["corrected_gain_m"],
            corrected_loss_m=st_hike["corrected_loss_m"],
            avg_speed_mps=st_hike["avg_speed_mps"],
            max_speed_mps=st_hike["max_speed_mps"],
            avg_hr=st_hike["avg_hr"],
            max_hr=st_hike["max_hr"],
            calories=1480,
            training_effect_aerobic=4.1,
            training_effect_anaerobic=0.9,
            has_gps=True,
            is_elevation_corrected=True,
        )
        replace_own_activity_tracks(
            conn,
            hike_id,
            [{"track_name": "Besseggen fjelltur", "track_role": "primary", "color": "#22c55e", "points": pts_hike, "waypoints": [], "stats": st_hike}],
        )

        # Activity D: Gravel / MTB Sjusjøen (Edge / Forerunner)
        dt_bike = datetime.now(timezone.utc) - timedelta(days=11, hours=4)
        pts_bike, st_bike = _generate_synthetic_track(
            [
                (61.1535, 10.6920, 810),
                (61.1690, 10.7150, 875),
                (61.1865, 10.7420, 935),
                (61.1780, 10.7790, 860),
                (61.1585, 10.7480, 835),
                (61.1535, 10.6920, 810),
            ],
            dt_bike,
            avg_speed_mps=6.1,
            hr_base=148,
            wobble_m=0.0002,
            pts_per_leg=20,
        )
        bike_id = upsert_activity(
            conn,
            external_id="demo_sjusjoen_gravel",
            source="demo",
            device_name="Garmin Forerunner 965",
            device_type="watch",
            name="Grussykling Sjusjøen rundt",
            activity_type="cycling",
            start_time=dt_bike.isoformat(),
            duration_sec=st_bike["duration_sec"],
            moving_duration_sec=st_bike["moving_duration_sec"],
            distance_m=st_bike["distance_m"],
            elevation_gain_m=st_bike["elevation_gain_m"],
            elevation_loss_m=st_bike["elevation_loss_m"],
            corrected_gain_m=st_bike["corrected_gain_m"],
            corrected_loss_m=st_bike["corrected_loss_m"],
            avg_speed_mps=st_bike["avg_speed_mps"],
            max_speed_mps=st_bike["max_speed_mps"],
            avg_hr=st_bike["avg_hr"],
            max_hr=st_bike["max_hr"],
            calories=890,
            avg_power=238,
            training_effect_aerobic=3.6,
            training_effect_anaerobic=1.8,
            has_gps=True,
            is_elevation_corrected=True,
        )
        replace_own_activity_tracks(
            conn,
            bike_id,
            [{"track_name": "Sjusjøen grussykling", "track_role": "primary", "color": "#22c55e", "points": pts_bike, "waypoints": [], "stats": st_bike}],
        )

        # 3. Sample Planned Route (Tryvann -> Kobberhaughytta)
        anchors = [
            {"id": "a1", "lat": 59.9882, "lon": 10.6675, "label": "Frognerseteren"},
            {"id": "a2", "lat": 60.0031, "lon": 10.6612, "label": "Tryvannstua"},
            {"id": "a3", "lat": 60.0175, "lon": 10.6480, "label": "Kobberhaughytta"},
        ]
        coords = DEMO_ROUTE_COORDS
        segments = [
            {"id": "s1", "from_anchor_id": "a1", "to_anchor_id": "a2", "mode": "freehand", "control_point": None, "coordinates": coords[:3], "distance_m": 1720, "snapped": False},
            {"id": "s2", "from_anchor_id": "a2", "to_anchor_id": "a3", "mode": "freehand", "control_point": None, "coordinates": coords[2:], "distance_m": 1780, "snapped": False},
        ]
        conn.execute(
            """
            INSERT INTO planned_routes (
                name, description, activity_profile, anchors_json, segments_json, coordinates_json,
                distance_m, elevation_gain_m, elevation_loss_m, estimated_duration_sec, is_demo
            ) VALUES (?, ?, 'trail', ?, ?, ?, 3500, 95, 110, 2600, 1)
            """,
            (
                DEMO_ROUTE_NAME,
                "Planlagt turrute i Nordmarka klar for GPX-eksport til klokke eller Alpha",
                json.dumps(anchors),
                json.dumps(segments),
                json.dumps(coords),
            ),
        )
    return True
