from __future__ import annotations

import importlib
import os
from pathlib import Path

from app.services.parsers import parse_gpx_bytes, parse_kml_bytes, parse_tcx_bytes


def test_upsert_activity_preserves_name_resets_corrections_and_retains_merged_tracks(tmp_path: Path) -> None:
    """Verify shared upsert_activity and replace_own_activity_tracks behavior across rescans."""
    db_file = tmp_path / "test_p6.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"

    import app.config as cfg_mod
    import app.db as db_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    db_mod.init_db()

    with db_mod.get_conn() as conn:
        act_id = db_mod.upsert_activity(
            conn,
            external_id="alpha_test.gpx",
            source="alpha_gpx",
            device_name="Garmin Alpha 300i",
            device_type="alpha",
            name="Original Navn",
            activity_type="hunting_dog_track",
            start_time="2026-10-01T08:00:00+00:00",
            distance_m=1500.0,
            corrected_gain_m=120.0,
            corrected_loss_m=115.0,
            has_gps=True,
            is_elevation_corrected=True,
            elevation_provider="kartverket",
        )
        db_mod.replace_own_activity_tracks(
            conn,
            act_id,
            [
                {
                    "track_name": "Handler",
                    "track_role": "handler",
                    "color": "#22c55e",
                    "points": [{"lat": 60.0, "lon": 10.0}],
                    "waypoints": [],
                    "stats": {"distance_m": 1500.0},
                }
            ],
        )
        # Simulate user rename and merged-in track from another activity
        conn.execute("UPDATE activities SET name = 'Mitt Egendefinerte Navn' WHERE id = ?", (act_id,))
        other_id = db_mod.upsert_activity(
            conn,
            external_id="watch_other",
            source="garmin_api",
            device_name="Fenix",
            device_type="watch",
            name="Watch",
            activity_type="running",
            start_time="2026-10-01T08:01:00+00:00",
        )
        conn.execute(
            """
            INSERT INTO activity_tracks (
                activity_id, track_name, track_role, color, points_json, waypoints_json, stats_json, merged_from_activity_id
            ) VALUES (?, 'Fenix HR', 'primary', '#38bdf8', '[{"lat":60.0,"lon":10.0,"hr":145}]', '[]', '{}', ?)
            """,
            (act_id, other_id),
        )

        # Re-import keeping name and resetting stale elevation/snap state
        act_id_2 = db_mod.upsert_activity(
            conn,
            external_id="alpha_test.gpx",
            source="alpha_gpx",
            device_name="Garmin Alpha 300i",
            device_type="alpha",
            name="Overskrevet Navn",
            activity_type="hunting_dog_track",
            start_time="2026-10-01T08:00:00+00:00",
            distance_m=1650.0,
            has_gps=True,
            preserve_name_on_update=True,
            reset_corrections_on_update=True,
        )
        assert act_id_2 == act_id
        db_mod.replace_own_activity_tracks(
            conn,
            act_id_2,
            [
                {
                    "track_name": "Handler Updated",
                    "track_role": "handler",
                    "color": "#22c55e",
                    "points": [{"lat": 60.01, "lon": 10.01}],
                    "waypoints": [],
                    "stats": {"distance_m": 1650.0},
                }
            ],
        )

        row = conn.execute(
            "SELECT name, distance_m, corrected_gain_m, is_elevation_corrected, elevation_provider FROM activities WHERE id = ?",
            (act_id,),
        ).fetchone()
        assert row["name"] == "Mitt Egendefinerte Navn"
        assert row["distance_m"] == 1650.0
        assert row["corrected_gain_m"] is None
        assert row["is_elevation_corrected"] == 0
        assert row["elevation_provider"] is None

        tracks = conn.execute(
            "SELECT track_name, merged_from_activity_id FROM activity_tracks WHERE activity_id = ? ORDER BY id ASC",
            (act_id,),
        ).fetchall()
        assert len(tracks) == 2
        # Own tracks must always remain ordered before retained merged tracks
        assert tracks[0]["track_name"] == "Handler Updated"
        assert tracks[0]["merged_from_activity_id"] is None
        assert tracks[1]["track_name"] == "Fenix HR"
        assert tracks[1]["merged_from_activity_id"] == other_id


def test_upsert_activity_preserves_fit_device_details_on_metadata_only_resync(tmp_path: Path) -> None:
    """Metadata-only Garmin resyncs without FIT files must not overwrite FIT-derived device info."""
    db_file = tmp_path / "test_p6_device.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"

    import app.config as cfg_mod
    import app.db as db_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    db_mod.init_db()

    with db_mod.get_conn() as conn:
        act_id = db_mod.upsert_activity(
            conn,
            external_id="garmin_999",
            source="garmin_api",
            device_name="Garmin Alpha 300i",
            device_type="alpha",
            name="Skogstur",
            activity_type="hunting_dog_track",
            start_time="2026-10-02T08:00:00+00:00",
            has_gps=True,
        )
        # Second incremental sync skips FIT download -> fallback numeric deviceId & watch type
        db_mod.upsert_activity(
            conn,
            external_id="garmin_999",
            source="garmin_api",
            device_name="3412345678",
            device_type="watch",
            name="Skogstur",
            activity_type="hunting_dog_track",
            start_time="2026-10-02T08:00:00+00:00",
            has_gps=False,
            preserve_device_on_update=True,
        )
        row = conn.execute("SELECT device_name, device_type FROM activities WHERE id = ?", (act_id,)).fetchone()
        assert row["device_name"] == "Garmin Alpha 300i"
        assert row["device_type"] == "alpha"


def test_merge_daily_health_preserves_explicit_zero_steps_and_distinguishes_missing() -> None:
    """Explicit steps=0 is kept when no source has >0, positive wins over 0, missing stays None."""
    from app.services.priority import DEFAULT_PRIORITIES, merge_daily_health_rows

    rows = [
        {"date": "2026-10-01", "source": "garmin_api", "steps": 0, "step_goal": 10000},
        {"date": "2026-10-02", "source": "garmin_api", "steps": 0, "step_goal": 10000},
        {"date": "2026-10-02", "source": "oura", "steps": 6400, "step_goal": None},
        {"date": "2026-10-03", "source": "oura", "steps": None, "step_goal": None, "hrv_ms": 52.0},
    ]
    merged = {r["date"]: r for r in merge_daily_health_rows(rows, DEFAULT_PRIORITIES)}
    assert merged["2026-10-01"]["steps"] == 0
    assert merged["2026-10-02"]["steps"] == 6400
    assert merged["2026-10-03"]["steps"] is None
    assert merged["2026-10-03"]["step_goal"] is None


def test_parsers_emit_consistent_summary_schema() -> None:
    """Verify GPX, TCX, and KML parsers return identical standardized summary keys."""
    gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="TestDevice">
  <trk><name>Tur</name><trkseg>
    <trkpt lat="60.0" lon="10.0"><ele>100</ele><time>2026-10-01T08:00:00Z</time></trkpt>
    <trkpt lat="60.001" lon="10.001"><ele>110</ele><time>2026-10-01T08:01:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
    tcx = b"""<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities><Activity Sport="Running"><Id>2026-10-01T08:00:00Z</Id>
    <Lap StartTime="2026-10-01T08:00:00Z"><Track>
      <Trackpoint><Time>2026-10-01T08:00:00Z</Time><Position><LatitudeDegrees>60.0</LatitudeDegrees><LongitudeDegrees>10.0</LongitudeDegrees></Position></Trackpoint>
      <Trackpoint><Time>2026-10-01T08:01:00Z</Time><Position><LatitudeDegrees>60.001</LatitudeDegrees><LongitudeDegrees>10.001</LongitudeDegrees></Position></Trackpoint>
    </Track></Lap>
  </Activity></Activities>
</TrainingCenterDatabase>"""
    kml = b"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document><Placemark><name>Track</name><LineString><coordinates>10.0,60.0,100 10.001,60.001,110</coordinates></LineString></Placemark></Document>
</kml>"""

    expected_keys = {
        "name",
        "activity_type",
        "device_name",
        "device_type",
        "start_time",
        "start_time_estimated",
        "duration_sec",
        "moving_duration_sec",
        "distance_m",
        "elevation_gain_m",
        "elevation_loss_m",
        "avg_speed_mps",
        "max_speed_mps",
        "avg_hr",
        "max_hr",
        "calories",
        "avg_cadence",
        "avg_power",
        "training_effect_aerobic",
        "training_effect_anaerobic",
        "has_gps",
        "tracks",
        "raw_metadata",
    }
    for parsed in (
        parse_gpx_bytes(gpx, "test.gpx"),
        parse_tcx_bytes(tcx, "test.tcx"),
        parse_kml_bytes(kml, "test.kml"),
    ):
        assert set(parsed.keys()) == expected_keys
        assert isinstance(parsed["start_time_estimated"], bool)
        assert parsed["has_gps"] is True


def test_kmz_without_timestamps_preserves_start_time_estimated() -> None:
    """KMZ aggregating KML documents without timestamps must retain start_time_estimated=True."""
    import io
    import zipfile
    from app.services.parsers import parse_kmz_bytes

    kml = b"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document><Placemark><name>NoTimeTrack</name><LineString><coordinates>10.0,60.0,100 10.002,60.002,115</coordinates></LineString></Placemark></Document>
</kml>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("doc.kml", kml)

    parsed_kmz = parse_kmz_bytes(buf.getvalue(), "notime.kmz")
    assert parsed_kmz["start_time_estimated"] is True
    assert parsed_kmz["has_gps"] is True
