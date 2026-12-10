from __future__ import annotations

import getpass
import json
import logging
import os
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import BASE_DIR, settings

logger = logging.getLogger(__name__)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT UNIQUE,
    source TEXT NOT NULL,
    device_name TEXT DEFAULT '',
    device_type TEXT DEFAULT 'watch',
    name TEXT NOT NULL,
    activity_type TEXT DEFAULT 'other',
    start_time TEXT NOT NULL,
    duration_sec REAL DEFAULT 0,
    moving_duration_sec REAL DEFAULT 0,
    distance_m REAL DEFAULT 0,
    elevation_gain_m REAL DEFAULT 0,
    elevation_loss_m REAL DEFAULT 0,
    corrected_gain_m REAL,
    corrected_loss_m REAL,
    avg_speed_mps REAL DEFAULT 0,
    max_speed_mps REAL DEFAULT 0,
    avg_hr INTEGER,
    max_hr INTEGER,
    calories INTEGER,
    avg_cadence REAL,
    avg_power REAL,
    training_effect_aerobic REAL,
    training_effect_anaerobic REAL,
    has_gps INTEGER DEFAULT 0,
    is_snapped INTEGER DEFAULT 0,
    is_elevation_corrected INTEGER DEFAULT 0,
    elevation_provider TEXT,
    start_time_estimated INTEGER DEFAULT 0,
    user_promoted_at TEXT,
    overlap_group_id TEXT,
    is_duplicate_hidden INTEGER DEFAULT 0,
    merged_from_ids_json TEXT DEFAULT '[]',
    raw_metadata_json TEXT DEFAULT '{}',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_activities_start_time ON activities(start_time DESC);
CREATE INDEX IF NOT EXISTS idx_activities_device_type ON activities(device_type);

CREATE TABLE IF NOT EXISTS activity_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
    track_name TEXT NOT NULL,
    track_role TEXT DEFAULT 'primary',
    color TEXT DEFAULT '#22c55e',
    points_json TEXT NOT NULL,
    snapped_points_json TEXT,
    waypoints_json TEXT DEFAULT '[]',
    stats_json TEXT DEFAULT '{}',
    merged_from_activity_id INTEGER
);

CREATE INDEX IF NOT EXISTS idx_tracks_activity_id ON activity_tracks(activity_id);

CREATE TABLE IF NOT EXISTS daily_health (
    date TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'garmin_api',
    steps INTEGER,
    step_goal INTEGER,
    resting_hr INTEGER,
    min_hr INTEGER,
    max_hr INTEGER,
    hrv_ms REAL,
    hrv_status TEXT,
    body_battery_high INTEGER,
    body_battery_low INTEGER,
    body_battery_charged INTEGER,
    body_battery_drained INTEGER,
    stress_avg INTEGER,
    stress_max INTEGER,
    spo2_avg REAL,
    respiration_avg REAL,
    calories_active INTEGER,
    calories_total INTEGER,
    hydration_ml INTEGER,
    weight_kg REAL,
    body_fat_pct REAL,
    muscle_mass_kg REAL,
    bmi REAL,
    bp_systolic INTEGER,
    bp_diastolic INTEGER,
    temp_deviation_c REAL,
    readiness_score INTEGER,
    resilience_level TEXT,
    vascular_age INTEGER,
    vo2_max REAL,
    fitness_age INTEGER,
    tags_json TEXT DEFAULT '[]',
    PRIMARY KEY (date, source)
);

CREATE INDEX IF NOT EXISTS idx_daily_health_date ON daily_health(date DESC);

CREATE TABLE IF NOT EXISTS sleep_records (
    date TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'garmin_api',
    sleep_start TEXT,
    sleep_end TEXT,
    duration_sec INTEGER DEFAULT 0,
    deep_sec INTEGER DEFAULT 0,
    light_sec INTEGER DEFAULT 0,
    rem_sec INTEGER DEFAULT 0,
    awake_sec INTEGER DEFAULT 0,
    sleep_score INTEGER,
    sleep_quality TEXT,
    avg_hr INTEGER,
    avg_hrv REAL,
    avg_spo2 REAL,
    avg_respiration REAL,
    restless_moments INTEGER,
    readiness_score INTEGER,
    temp_deviation_c REAL,
    tags_json TEXT DEFAULT '[]',
    stages_json TEXT DEFAULT '[]',
    PRIMARY KEY (date, source)
);

CREATE INDEX IF NOT EXISTS idx_sleep_date ON sleep_records(date DESC);

CREATE TABLE IF NOT EXISTS planned_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    activity_profile TEXT DEFAULT 'trail',
    anchors_json TEXT NOT NULL,
    segments_json TEXT NOT NULL,
    coordinates_json TEXT NOT NULL,
    distance_m REAL DEFAULT 0,
    elevation_gain_m REAL DEFAULT 0,
    elevation_loss_m REAL DEFAULT 0,
    estimated_duration_sec REAL DEFAULT 0,
    is_demo INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS provider_tokens (
    provider TEXT PRIMARY KEY,
    auth_type TEXT NOT NULL DEFAULT 'oauth2',
    client_id TEXT DEFAULT '',
    client_secret TEXT DEFAULT '',
    access_token TEXT DEFAULT '',
    refresh_token TEXT DEFAULT '',
    expires_at TEXT,
    scope TEXT DEFAULT '',
    extra_json TEXT DEFAULT '{}',
    last_sync_at TEXT,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _restrict_path_permissions(path: Path, *, is_dir: bool = False) -> None:
    if not path.exists():
        return
    if os.name == "posix":
        try:
            os.chmod(path, 0o700 if is_dir else 0o600)
        except OSError as exc:
            logger.warning("Could not restrict POSIX permissions for %s: %s", path, exc)
    elif os.name == "nt":
        try:
            user = os.environ.get("USERNAME") or getpass.getuser()
            domain = os.environ.get("USERDOMAIN")
            principal = f"{domain}\\{user}" if domain and user else user
            if not principal:
                return
            kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "timeout": 5,
                "check": False,
            }
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            grant = f"{principal}:(OI)(CI)F" if is_dir else f"{principal}:(F)"
            system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
            icacls_exe = os.path.join(system_root, "System32", "icacls.exe")
            res = subprocess.run(
                [icacls_exe, str(path), "/inheritance:r", "/grant:r", grant],
                **kwargs,
            )
            if res.returncode != 0:
                logger.warning("Could not restrict Windows ACL for %s: %s", path, res.stderr.strip())
        except Exception as exc:
            logger.warning("Could not restrict Windows ACL for %s: %s", path, exc)


def _restrict_db_permissions(db_path: Path) -> None:
    _restrict_path_permissions(db_path, is_dir=False)


def _restrict_storage_permissions(db_path: Path) -> None:
    """Restrict permissions on the app's data directory (only when DB lives inside BASE_DIR/data), SQLite file, and optional .env."""
    data_root = (BASE_DIR / "data").resolve()
    try:
        inside_app_data = db_path.parent.resolve().is_relative_to(data_root)
    except OSError:
        inside_app_data = False
    if inside_app_data:
        _restrict_path_permissions(db_path.parent, is_dir=True)
    _restrict_path_permissions(db_path, is_dir=False)
    env_file = BASE_DIR / ".env"
    if env_file.is_file():
        _restrict_path_permissions(env_file, is_dir=False)


def _connect(db_path: Path) -> sqlite3.Connection:
    newly_created = not db_path.exists()
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    if newly_created:
        _restrict_db_permissions(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _pk_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = [r for r in conn.execute(f"PRAGMA table_info({table})").fetchall() if r["pk"] > 0]
    rows.sort(key=lambda r: r["pk"])
    return [r["name"] for r in rows]


@contextmanager
def _atomic_table_rebuild(conn: sqlite3.Connection) -> Iterator[None]:
    """Run SQLite DDL table rebuilds inside an explicit atomic transaction."""
    if conn.in_transaction:
        conn.commit()
    prev_iso = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT")
    finally:
        conn.isolation_level = prev_iso


def _migrate_existing_tables(conn: sqlite3.Connection) -> None:
    """Non-destructive schema upgrades for existing single-source SQLite databases."""
    # 1. activities new columns
    act_cols = set(_table_columns(conn, "activities"))
    for col, ddl in (
        ("elevation_provider", "TEXT"),
        ("start_time_estimated", "INTEGER DEFAULT 0"),
        ("user_promoted_at", "TEXT"),
        ("overlap_group_id", "TEXT"),
        ("is_duplicate_hidden", "INTEGER DEFAULT 0"),
        ("merged_from_ids_json", "TEXT DEFAULT '[]'"),
    ):
        if col not in act_cols:
            conn.execute(f"ALTER TABLE activities ADD COLUMN {col} {ddl}")

    trk_cols = set(_table_columns(conn, "activity_tracks"))
    if "merged_from_activity_id" not in trk_cols:
        conn.execute("ALTER TABLE activity_tracks ADD COLUMN merged_from_activity_id INTEGER")

    route_cols = set(_table_columns(conn, "planned_routes"))
    if "is_demo" not in route_cols:
        conn.execute("ALTER TABLE planned_routes ADD COLUMN is_demo INTEGER DEFAULT 0")

    # 2. daily_health composite PK (date, source) + new columns
    dh_pk = _pk_columns(conn, "daily_health")
    if dh_pk == ["date"]:
        with _atomic_table_rebuild(conn):
            conn.execute("DROP TABLE IF EXISTS daily_health_v2;")
            conn.execute(
                """
                CREATE TABLE daily_health_v2 (
                    date TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'garmin_api',
                    steps INTEGER,
                    step_goal INTEGER,
                    resting_hr INTEGER,
                    min_hr INTEGER,
                    max_hr INTEGER,
                    hrv_ms REAL,
                    hrv_status TEXT,
                    body_battery_high INTEGER,
                    body_battery_low INTEGER,
                    body_battery_charged INTEGER,
                    body_battery_drained INTEGER,
                    stress_avg INTEGER,
                    stress_max INTEGER,
                    spo2_avg REAL,
                    respiration_avg REAL,
                    calories_active INTEGER,
                    calories_total INTEGER,
                    hydration_ml INTEGER,
                    weight_kg REAL,
                    body_fat_pct REAL,
                    muscle_mass_kg REAL,
                    bmi REAL,
                    bp_systolic INTEGER,
                    bp_diastolic INTEGER,
                    temp_deviation_c REAL,
                    readiness_score INTEGER,
                    resilience_level TEXT,
                    vascular_age INTEGER,
                    vo2_max REAL,
                    fitness_age INTEGER,
                    tags_json TEXT DEFAULT '[]',
                    PRIMARY KEY (date, source)
                );
                """
            )
            conn.execute(
                """
                INSERT INTO daily_health_v2 (
                    date, source, steps, step_goal, resting_hr, min_hr, max_hr, hrv_ms, hrv_status,
                    body_battery_high, body_battery_low, body_battery_charged, body_battery_drained,
                    stress_avg, stress_max, spo2_avg, respiration_avg, calories_active, calories_total,
                    hydration_ml, weight_kg, vo2_max, fitness_age
                )
                SELECT date, COALESCE(NULLIF(source, ''), 'garmin_api'), steps, step_goal, resting_hr, min_hr, max_hr,
                       hrv_ms, hrv_status, body_battery_high, body_battery_low, body_battery_charged,
                       body_battery_drained, stress_avg, stress_max, spo2_avg, respiration_avg,
                       calories_active, calories_total, hydration_ml, weight_kg, vo2_max, fitness_age
                FROM daily_health;
                """
            )
            conn.execute("DROP TABLE daily_health;")
            conn.execute("ALTER TABLE daily_health_v2 RENAME TO daily_health;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_health_date ON daily_health(date DESC);")

    # 3. sleep_records composite PK (date, source) + new columns
    sl_pk = _pk_columns(conn, "sleep_records")
    if sl_pk == ["date"]:
        with _atomic_table_rebuild(conn):
            conn.execute("DROP TABLE IF EXISTS sleep_records_v2;")
            conn.execute(
                """
                CREATE TABLE sleep_records_v2 (
                    date TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'garmin_api',
                    sleep_start TEXT,
                    sleep_end TEXT,
                    duration_sec INTEGER DEFAULT 0,
                    deep_sec INTEGER DEFAULT 0,
                    light_sec INTEGER DEFAULT 0,
                    rem_sec INTEGER DEFAULT 0,
                    awake_sec INTEGER DEFAULT 0,
                    sleep_score INTEGER,
                    sleep_quality TEXT,
                    avg_hr INTEGER,
                    avg_hrv REAL,
                    avg_spo2 REAL,
                    avg_respiration REAL,
                    restless_moments INTEGER,
                    readiness_score INTEGER,
                    temp_deviation_c REAL,
                    tags_json TEXT DEFAULT '[]',
                    stages_json TEXT DEFAULT '[]',
                    PRIMARY KEY (date, source)
                );
                """
            )
            conn.execute(
                """
                INSERT INTO sleep_records_v2 (
                    date, source, sleep_start, sleep_end, duration_sec, deep_sec, light_sec, rem_sec,
                    awake_sec, sleep_score, sleep_quality, avg_hr, avg_hrv, avg_spo2, avg_respiration,
                    restless_moments, stages_json
                )
                SELECT date, COALESCE(NULLIF(source, ''), 'garmin_api'), sleep_start, sleep_end, duration_sec,
                       deep_sec, light_sec, rem_sec, awake_sec, sleep_score, sleep_quality, avg_hr, avg_hrv,
                       avg_spo2, avg_respiration, restless_moments, stages_json
                FROM sleep_records;
                """
            )
            conn.execute("DROP TABLE sleep_records;")
            conn.execute("ALTER TABLE sleep_records_v2 RENAME TO sleep_records;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sleep_date ON sleep_records(date DESC);")

    # 4. E1: Clear fabricated 0/10000 steps on sources that do not supply step counts (Withings)
    _migrate_withings_steps_null(conn)

    # 5. E5: Mark legacy unmodified demo routes as is_demo = 1 only when BOTH name and coordinates match
    _migrate_demo_routes(conn)

    # 6. E4: Normalize existing activity start_time values to UTC ISO-8601 (+00:00)
    _migrate_activity_timestamps_to_utc(conn)

    # 7. A5: Remove legacy DEFAULT 0 / DEFAULT 10000 on daily_health and clear fabricated step_goal
    _migrate_daily_health_step_goal(conn)


def _migrate_withings_steps_null(conn: sqlite3.Connection) -> None:
    done = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'migration_withings_steps_null_v1'"
    ).fetchone()
    if done and done["value"] == "1":
        return
    conn.execute("UPDATE daily_health SET steps = NULL, step_goal = NULL WHERE source = 'withings'")
    conn.execute(
        "INSERT INTO app_settings(key, value) VALUES ('migration_withings_steps_null_v1', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )


def _migrate_daily_health_step_goal(conn: sqlite3.Connection) -> None:
    done = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'migration_step_goal_null_v1'"
    ).fetchone()
    if done and done["value"] == "1":
        return

    info = conn.execute("PRAGMA table_info(daily_health)").fetchall()
    needs_rebuild = any(
        r["name"] in ("steps", "step_goal") and r["dflt_value"] is not None
        for r in info
    )
    if needs_rebuild:
        target_cols = [
            "date", "source", "steps", "step_goal", "resting_hr", "min_hr", "max_hr",
            "hrv_ms", "hrv_status", "body_battery_high", "body_battery_low",
            "body_battery_charged", "body_battery_drained", "stress_avg", "stress_max",
            "spo2_avg", "respiration_avg", "calories_active", "calories_total",
            "hydration_ml", "weight_kg", "body_fat_pct", "muscle_mass_kg", "bmi",
            "bp_systolic", "bp_diastolic", "temp_deviation_c", "readiness_score",
            "resilience_level", "vascular_age", "vo2_max", "fitness_age", "tags_json",
        ]
        existing_cols = {r["name"] for r in info}
        copy_cols = [c for c in target_cols if c in existing_cols]
        cols_csv = ", ".join(copy_cols)
        with _atomic_table_rebuild(conn):
            conn.execute("DROP TABLE IF EXISTS daily_health_v3;")
            conn.execute(
                """
                CREATE TABLE daily_health_v3 (
                    date TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'garmin_api',
                    steps INTEGER,
                    step_goal INTEGER,
                    resting_hr INTEGER,
                    min_hr INTEGER,
                    max_hr INTEGER,
                    hrv_ms REAL,
                    hrv_status TEXT,
                    body_battery_high INTEGER,
                    body_battery_low INTEGER,
                    body_battery_charged INTEGER,
                    body_battery_drained INTEGER,
                    stress_avg INTEGER,
                    stress_max INTEGER,
                    spo2_avg REAL,
                    respiration_avg REAL,
                    calories_active INTEGER,
                    calories_total INTEGER,
                    hydration_ml INTEGER,
                    weight_kg REAL,
                    body_fat_pct REAL,
                    muscle_mass_kg REAL,
                    bmi REAL,
                    bp_systolic INTEGER,
                    bp_diastolic INTEGER,
                    temp_deviation_c REAL,
                    readiness_score INTEGER,
                    resilience_level TEXT,
                    vascular_age INTEGER,
                    vo2_max REAL,
                    fitness_age INTEGER,
                    tags_json TEXT DEFAULT '[]',
                    PRIMARY KEY (date, source)
                );
                """
            )
            conn.execute(f"INSERT INTO daily_health_v3 ({cols_csv}) SELECT {cols_csv} FROM daily_health;")
            conn.execute("DROP TABLE daily_health;")
            conn.execute("ALTER TABLE daily_health_v3 RENAME TO daily_health;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_health_date ON daily_health(date DESC);")

    conn.execute("UPDATE daily_health SET step_goal = NULL WHERE source IN ('oura', 'intervals', 'withings')")
    conn.execute(
        "INSERT INTO app_settings(key, value) VALUES ('migration_step_goal_null_v1', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )


def _migrate_demo_routes(conn: sqlite3.Connection) -> None:
    done = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'migration_demo_routes_v1'"
    ).fetchone()
    if done and done["value"] == "1":
        return

    from .services.sample_data import DEMO_ROUTE_COORDS, DEMO_ROUTE_NAME

    rows = conn.execute(
        "SELECT id, coordinates_json FROM planned_routes WHERE is_demo = 0 AND name = ?",
        (DEMO_ROUTE_NAME,),
    ).fetchall()
    for row in rows:
        try:
            coords = json.loads(row["coordinates_json"] or "[]")
        except Exception:
            continue
        if coords == DEMO_ROUTE_COORDS:
            conn.execute("UPDATE planned_routes SET is_demo = 1 WHERE id = ?", (row["id"],))

    conn.execute(
        "INSERT INTO app_settings(key, value) VALUES ('migration_demo_routes_v1', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )


def _migrate_activity_timestamps_to_utc(conn: sqlite3.Connection) -> None:
    done = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'migration_activity_utc_v1'"
    ).fetchone()
    if done and done["value"] == "1":
        return

    from datetime import datetime, timezone

    rows = conn.execute("SELECT id, start_time, raw_metadata_json FROM activities").fetchall()
    for row in rows:
        raw_st = (row["start_time"] or "").strip()
        if not raw_st:
            continue
        # Already canonical UTC with +00:00? Still check if raw_metadata has a more authoritative UTC field when naive.
        candidate = raw_st
        try:
            meta = json.loads(row["raw_metadata_json"] or "{}")
            if isinstance(meta, dict) and ("+" not in raw_st and not raw_st.endswith("Z")):
                gmt_val = meta.get("startTimeGMT") or meta.get("start_date")
                if isinstance(gmt_val, str) and gmt_val.strip():
                    candidate = gmt_val.strip()
        except Exception:
            pass

        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00").replace(" ", "T"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            utc_iso = parsed.astimezone(timezone.utc).isoformat()
            if utc_iso != raw_st:
                conn.execute("UPDATE activities SET start_time = ? WHERE id = ?", (utc_iso, row["id"]))
        except ValueError:
            continue

    conn.execute(
        "INSERT INTO app_settings(key, value) VALUES ('migration_activity_utc_v1', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )


def init_db(db_path: Path | None = None) -> None:
    path = db_path or settings.sqlite_path
    with _connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate_existing_tables(conn)
        conn.commit()
    _restrict_storage_permissions(path)


@contextmanager
def get_conn(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    path = db_path or settings.sqlite_path
    conn = _connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def upsert_activity(
    conn: sqlite3.Connection,
    *,
    external_id: str | None,
    source: str,
    device_name: str,
    device_type: str,
    name: str,
    activity_type: str,
    start_time: str,
    start_time_estimated: bool = False,
    duration_sec: float | None = None,
    moving_duration_sec: float | None = None,
    distance_m: float | None = None,
    elevation_gain_m: float | None = None,
    elevation_loss_m: float | None = None,
    corrected_gain_m: float | None = None,
    corrected_loss_m: float | None = None,
    avg_speed_mps: float | None = None,
    max_speed_mps: float | None = None,
    avg_hr: int | None = None,
    max_hr: int | None = None,
    calories: int | None = None,
    avg_cadence: float | None = None,
    avg_power: float | None = None,
    training_effect_aerobic: float | None = None,
    training_effect_anaerobic: float | None = None,
    has_gps: bool = False,
    is_elevation_corrected: bool = False,
    elevation_provider: str | None = None,
    raw_metadata: dict[str, Any] | None = None,
    preserve_name_on_update: bool = False,
    preserve_device_on_update: bool = False,
    reset_corrections_on_update: bool = False,
    allow_file_source_update: bool = False,
) -> int:
    """Insert or update an activity row cleanly without losing merged tracks or manual edits."""
    existing = (
        conn.execute(
            "SELECT id, source, name, device_name, device_type, raw_metadata_json FROM activities WHERE external_id = ?",
            (external_id,),
        ).fetchone()
        if external_id
        else None
    )
    meta_json = json.dumps(raw_metadata) if raw_metadata is not None else "{}"
    est_int = 1 if start_time_estimated else 0

    if existing:
        act_id = int(existing["id"])
        has_retained = bool(
            conn.execute("SELECT 1 FROM activity_tracks WHERE activity_id = ? LIMIT 1", (act_id,)).fetchone()
        )
        gps_int = 1 if (has_gps or has_retained) else 0
        eff_source = (
            source
            if (allow_file_source_update and existing["source"] in ("alpha_gpx", "manual_upload"))
            else existing["source"]
        )
        eff_name = existing["name"] if preserve_name_on_update else name
        eff_device_name = (existing["device_name"] or device_name) if preserve_device_on_update else device_name
        eff_device_type = (existing["device_type"] or device_type) if preserve_device_on_update else device_type
        eff_meta = meta_json if raw_metadata is not None else (existing["raw_metadata_json"] or "{}")

        set_clauses = [
            "source = ?",
            "device_name = COALESCE(NULLIF(?, ''), device_name)",
            "device_type = ?",
            "name = ?",
            "activity_type = ?",
            "start_time = ?",
            "start_time_estimated = ?",
            "duration_sec = ?",
            "moving_duration_sec = ?",
            "distance_m = ?",
            "elevation_gain_m = ?",
            "elevation_loss_m = ?",
            "avg_speed_mps = ?",
            "max_speed_mps = ?",
            "avg_hr = COALESCE(?, avg_hr)",
            "max_hr = COALESCE(?, max_hr)",
            "calories = COALESCE(?, calories)",
            "avg_cadence = COALESCE(?, avg_cadence)",
            "avg_power = COALESCE(?, avg_power)",
            "training_effect_aerobic = COALESCE(?, training_effect_aerobic)",
            "training_effect_anaerobic = COALESCE(?, training_effect_anaerobic)",
            "has_gps = ?",
            "raw_metadata_json = ?",
        ]
        if reset_corrections_on_update:
            set_clauses.extend([
                "corrected_gain_m = NULL",
                "corrected_loss_m = NULL",
                "is_elevation_corrected = 0",
                "elevation_provider = NULL",
                "is_snapped = 0",
            ])

        conn.execute(
            f"UPDATE activities SET {', '.join(set_clauses)} WHERE id = ?",
            (
                eff_source,
                eff_device_name,
                eff_device_type,
                eff_name,
                activity_type,
                start_time,
                est_int,
                duration_sec,
                moving_duration_sec,
                distance_m,
                elevation_gain_m,
                elevation_loss_m,
                avg_speed_mps,
                max_speed_mps,
                avg_hr,
                max_hr,
                calories,
                avg_cadence,
                avg_power,
                training_effect_aerobic,
                training_effect_anaerobic,
                gps_int,
                eff_meta,
                act_id,
            ),
        )
        return act_id

    cur = conn.execute(
        """
        INSERT INTO activities (
            external_id, source, device_name, device_type, name, activity_type,
            start_time, start_time_estimated, duration_sec, moving_duration_sec, distance_m,
            elevation_gain_m, elevation_loss_m, corrected_gain_m, corrected_loss_m,
            avg_speed_mps, max_speed_mps, avg_hr, max_hr, calories, avg_cadence, avg_power,
            training_effect_aerobic, training_effect_anaerobic,
            has_gps, is_elevation_corrected, elevation_provider, raw_metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            external_id,
            source,
            device_name,
            device_type,
            name,
            activity_type,
            start_time,
            est_int,
            duration_sec,
            moving_duration_sec,
            distance_m,
            elevation_gain_m,
            elevation_loss_m,
            corrected_gain_m,
            corrected_loss_m,
            avg_speed_mps,
            max_speed_mps,
            avg_hr,
            max_hr,
            calories,
            avg_cadence,
            avg_power,
            training_effect_aerobic,
            training_effect_anaerobic,
            1 if has_gps else 0,
            1 if is_elevation_corrected else 0,
            elevation_provider,
            meta_json,
        ),
    )
    return int(cur.lastrowid)


def upsert_parsed_activity(
    conn: sqlite3.Connection,
    parsed: dict[str, Any],
    *,
    external_id: str,
    preserve_name_on_update: bool = False,
    reset_corrections_on_update: bool = False,
) -> int:
    """Persist a parsed activity dict consistently across uploads and folder scans."""
    device_type = parsed.get("device_type", "watch")
    source = "alpha_gpx" if device_type == "alpha" else "manual_upload"
    return upsert_activity(
        conn,
        external_id=external_id,
        source=source,
        device_name=parsed.get("device_name", ""),
        device_type=device_type,
        name=parsed["name"],
        activity_type=parsed.get("activity_type", "other"),
        start_time=parsed["start_time"],
        start_time_estimated=bool(parsed.get("start_time_estimated")),
        duration_sec=parsed.get("duration_sec"),
        moving_duration_sec=parsed.get("moving_duration_sec"),
        distance_m=parsed.get("distance_m"),
        elevation_gain_m=parsed.get("elevation_gain_m"),
        elevation_loss_m=parsed.get("elevation_loss_m"),
        avg_speed_mps=parsed.get("avg_speed_mps"),
        max_speed_mps=parsed.get("max_speed_mps"),
        avg_hr=parsed.get("avg_hr"),
        max_hr=parsed.get("max_hr"),
        calories=parsed.get("calories"),
        avg_cadence=parsed.get("avg_cadence"),
        avg_power=parsed.get("avg_power"),
        training_effect_aerobic=parsed.get("training_effect_aerobic"),
        training_effect_anaerobic=parsed.get("training_effect_anaerobic"),
        has_gps=bool(parsed.get("has_gps")),
        raw_metadata=parsed.get("raw_metadata", {}),
        preserve_name_on_update=preserve_name_on_update,
        reset_corrections_on_update=reset_corrections_on_update,
        allow_file_source_update=True,
    )


def replace_own_activity_tracks(
    conn: sqlite3.Connection,
    activity_id: int,
    tracks: list[dict[str, Any]],
) -> None:
    """Replace an activity's own tracks while preserving merged-in tracks after own tracks."""
    retained_merged = conn.execute(
        """
        SELECT track_name, track_role, color, points_json, snapped_points_json,
               waypoints_json, stats_json, merged_from_activity_id
        FROM activity_tracks
        WHERE activity_id = ? AND merged_from_activity_id IS NOT NULL
        ORDER BY id ASC
        """,
        (activity_id,),
    ).fetchall()
    conn.execute("DELETE FROM activity_tracks WHERE activity_id = ?", (activity_id,))
    for trk in tracks:
        conn.execute(
            """
            INSERT INTO activity_tracks (
                activity_id, track_name, track_role, color, points_json, waypoints_json, stats_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                activity_id,
                trk["track_name"],
                trk.get("track_role", "primary"),
                trk.get("color", "#22c55e"),
                json.dumps(trk["points"]),
                json.dumps(trk.get("waypoints", [])),
                json.dumps(trk.get("stats", {})),
            ),
        )
    for row in retained_merged:
        conn.execute(
            """
            INSERT INTO activity_tracks (
                activity_id, track_name, track_role, color, points_json, snapped_points_json,
                waypoints_json, stats_json, merged_from_activity_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                activity_id,
                row["track_name"],
                row["track_role"],
                row["color"],
                row["points_json"],
                row["snapped_points_json"],
                row["waypoints_json"],
                row["stats_json"],
                row["merged_from_activity_id"],
            ),
        )
