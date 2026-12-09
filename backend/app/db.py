from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import settings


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
    steps INTEGER DEFAULT 0,
    step_goal INTEGER DEFAULT 10000,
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


def _restrict_db_permissions(db_path: Path) -> None:
    if os.name == "posix" and db_path.exists():
        os.chmod(db_path, 0o600)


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
        conn.execute(
            """
            CREATE TABLE daily_health_v2 (
                date TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'garmin_api',
                steps INTEGER DEFAULT 0,
                step_goal INTEGER DEFAULT 10000,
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


def init_db(db_path: Path | None = None) -> None:
    path = db_path or settings.sqlite_path
    with _connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate_existing_tables(conn)
        conn.commit()
    _restrict_db_permissions(path)


@contextmanager
def get_conn(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    path = db_path or settings.sqlite_path
    conn = _connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()
