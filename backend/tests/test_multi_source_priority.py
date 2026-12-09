import importlib
import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from app.services.parsers import parse_tcx_bytes
from app.services.priority import merge_daily_health_rows, merge_sleep_rows


def _make_client(tmp_path: Path) -> TestClient:
    db_file = tmp_path / "test_multi.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost")


def test_per_domain_priority_merges_oura_garmin_withings():
    priorities = {
        "sleep": ["oura", "garmin_api"],
        "recovery": ["oura", "garmin_api"],
        "body": ["withings", "garmin_api"],
        "daily_activity": ["garmin_api", "oura"],
        "activities": ["garmin_api", "oura"],
    }
    raw_health = [
        {
            "date": "2026-12-09",
            "source": "garmin_api",
            "steps": 12400,
            "hrv_ms": 58.0,
            "resting_hr": 50,
            "weight_kg": 76.5,
            "body_battery_high": 85,
            "tags_json": "[]",
        },
        {
            "date": "2026-12-09",
            "source": "oura",
            "steps": 9800,
            "hrv_ms": 64.5,
            "resting_hr": 48,
            "readiness_score": 88,
            "temp_deviation_c": -0.15,
            "tags_json": json.dumps(["Sauna"]),
        },
        {
            "date": "2026-12-09",
            "source": "withings",
            "weight_kg": 75.8,
            "body_fat_pct": 14.9,
            "bp_systolic": 118,
            "bp_diastolic": 76,
            "tags_json": "[]",
        },
    ]

    merged = merge_daily_health_rows(raw_health, priorities)
    assert len(merged) == 1
    row = merged[0]
    # Oura wins recovery, Garmin wins steps, Withings wins weight & BP
    assert row["hrv_ms"] == 64.5
    assert row["readiness_score"] == 88
    assert row["temp_deviation_c"] == -0.15
    assert row["steps"] == 12400
    assert row["weight_kg"] == 75.8
    assert row["bp_systolic"] == 118
    assert row["bp_diastolic"] == 76
    assert row["tags"] == ["Sauna"]

    raw_sleep = [
        {"date": "2026-12-09", "source": "garmin_api", "duration_sec": 26000, "sleep_score": 76},
        {"date": "2026-12-09", "source": "oura", "duration_sec": 27200, "sleep_score": 86, "avg_hrv": 64.5},
    ]
    merged_sleep = merge_sleep_rows(raw_sleep, priorities)
    assert merged_sleep[0]["source"] == "oura"
    assert merged_sleep[0]["sleep_score"] == 86
    assert set(merged_sleep[0]["available_sources"]) == {"garmin_api", "oura"}


def test_tcx_parser_and_overlap_merge(tmp_path: Path):
    tcx = b"""<?xml version="1.0" encoding="UTF-8"?>
    <TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
      <Activities>
        <Activity Sport="Running">
          <Id>2026-12-09T09:00:00Z</Id>
          <Lap StartTime="2026-12-09T09:00:00Z">
            <Track>
              <Trackpoint>
                <Time>2026-12-09T09:00:00Z</Time>
                <Position><LatitudeDegrees>59.950</LatitudeDegrees><LongitudeDegrees>10.720</LongitudeDegrees></Position>
                <AltitudeMeters>150</AltitudeMeters>
                <HeartRateBpm><Value>142</Value></HeartRateBpm>
              </Trackpoint>
              <Trackpoint>
                <Time>2026-12-09T09:10:00Z</Time>
                <Position><LatitudeDegrees>59.960</LatitudeDegrees><LongitudeDegrees>10.725</LongitudeDegrees></Position>
                <AltitudeMeters>190</AltitudeMeters>
                <HeartRateBpm><Value>156</Value></HeartRateBpm>
              </Trackpoint>
            </Track>
          </Lap>
        </Activity>
      </Activities>
    </TrainingCenterDatabase>"""

    parsed = parse_tcx_bytes(tcx, "polar_run.tcx")
    assert parsed["activity_type"] == "running"
    assert parsed["avg_hr"] == 149
    assert parsed["distance_m"] > 1000

    with _make_client(tmp_path) as client:
        # Upload watch TCX + concurrent Alpha GPX at the same timestamp
        up1 = client.post("/api/activities/upload", files={"file": ("watch.tcx", tcx, "application/xml")})
        assert up1.status_code == 200
        gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
        <gpx version="1.1" creator="Garmin Alpha 300i" xmlns="http://www.topografix.com/GPX/1/1">
          <trk><name>Birk T20 Dog</name><trkseg>
            <trkpt lat="59.950" lon="10.720"><ele>150</ele><time>2026-12-09T09:01:00Z</time></trkpt>
            <trkpt lat="59.962" lon="10.730"><ele>200</ele><time>2026-12-09T09:11:00Z</time></trkpt>
          </trkseg></trk>
        </gpx>"""
        up2 = client.post("/api/activities/upload", files={"file": ("alpha.gpx", gpx, "application/gpx+xml")})
        assert up2.status_code == 200

        visible = client.get("/api/activities").json()
        all_acts = client.get("/api/activities?include_duplicates=true").json()
        assert len(visible) == 1
        assert len(all_acts) == 2

        prim_id = visible[0]["id"]
        sec_id = next(a["id"] for a in all_acts if a["id"] != prim_id)
        merged = client.post(f"/api/activities/{prim_id}/merge/{sec_id}")
        assert merged.status_code == 200
        assert merged.json()["tracks_copied"] == 1

        detail = client.get(f"/api/activities/{prim_id}").json()
        assert len(detail["tracks"]) == 2
