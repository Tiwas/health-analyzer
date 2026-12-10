import importlib
import json
import os
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient


def _make_client(tmp_path: Path, *, seed_demo: bool = False) -> tuple[TestClient, object]:
    db_file = tmp_path / "test_r2_e.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "true" if seed_demo else "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")
    os.environ.pop("ALLOWED_HOSTS", None)
    os.environ.pop("CORS_ORIGINS", None)

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), db_mod


@pytest.mark.anyio
async def test_e1_withings_sync_leaves_steps_null_and_migration_clears_existing(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        from app.services.providers import _sync_withings

        today_s = date.today().isoformat()
        ts = int(__import__("datetime").datetime.now(__import__("datetime").timezone.utc).timestamp())

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "status": 0,
                    "body": {
                        "measuregrps": [
                            {
                                "date": ts,
                                "measures": [
                                    {"type": 1, "value": 78500, "unit": -3},  # 78.5 kg
                                    {"type": 6, "value": 162, "unit": -1},  # 16.2% fat
                                ],
                            }
                        ]
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as ac:
            await _sync_withings(ac, "fake_tok", date.today(), date.today())

        days = client.get("/api/health/daily?days=7").json()
        row = next(d for d in days if d["date"] == today_s)
        assert row["weight_kg"] == 78.5
        assert row["steps"] is None
        assert row["step_goal"] is None
        assert (row.get("sources_used") or {}).get("daily_activity") != "withings"

        # Migration must also clear legacy 0/10000 values on existing withings rows
        with db_mod.get_conn() as conn:
            conn.execute(
                "UPDATE daily_health SET steps = 0, step_goal = 10000 WHERE source = 'withings' AND date = ?",
                (today_s,),
            )
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            migrated = conn.execute(
                "SELECT steps, step_goal FROM daily_health WHERE source = 'withings' AND date = ?",
                (today_s,),
            ).fetchone()
        assert migrated["steps"] is None
        assert migrated["step_goal"] is None


def test_e2_estimated_start_times_excluded_from_overlap_detection(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    gpx_no_time = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>NoTime GPX</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100</ele></trkpt>
  <trkpt lat="60.11" lon="10.11"><ele>120</ele></trkpt>
</trkseg></trk></gpx>"""
    kml_no_time = b"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
  <Placemark><name>NoTime KML</name><LineString><coordinates>10.2,60.2,100 10.21,60.21,120</coordinates></LineString></Placemark>
</Document></kml>"""

    with client:
        r1 = client.post("/api/activities/upload", files={"file": ("a.gpx", gpx_no_time, "application/gpx+xml")})
        r2 = client.post("/api/activities/upload", files={"file": ("b.kml", kml_no_time, "application/vnd.google-earth.kml+xml")})
        assert r1.status_code == 200 and r2.status_code == 200

        acts = client.get("/api/activities").json()
        assert len(acts) == 2
        assert all(not a["is_duplicate_hidden"] for a in acts)
        assert all(a["overlap_group_id"] is None for a in acts)


def test_e4_file_timestamps_converted_to_utc_and_migrated(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    gpx_offset = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Oslo Run</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100</ele><time>2024-06-01T10:00:00+02:00</time></trkpt>
  <trkpt lat="60.11" lon="10.11"><ele>120</ele><time>2024-06-01T10:05:00+02:00</time></trkpt>
</trkseg></trk></gpx>"""

    with client:
        r = client.post("/api/activities/upload", files={"file": ("oslo.gpx", gpx_offset, "application/gpx+xml")})
        assert r.status_code == 200
        act = client.get(f"/api/activities/{r.json()['id']}").json()
        assert act["start_time"] == "2024-06-01T08:00:00+00:00"
        assert act["tracks"][0]["points"][0]["time"] == "2024-06-01T08:00:00+00:00"

        # Existing DB row with offset + legacy row with startTimeGMT in raw_metadata_json get migrated to UTC
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO activities (external_id, source, name, start_time, raw_metadata_json)
                VALUES ('legacy_off', 'manual_upload', 'Legacy Offset', '2024-07-01T12:30:00+02:00', '{}')
                """
            )
            conn.execute(
                """
                INSERT INTO activities (external_id, source, name, start_time, raw_metadata_json)
                VALUES ('legacy_gmt', 'garmin_api', 'Legacy Garmin', '2024-07-02 14:00:00', ?)
                """,
                (json.dumps({"startTimeGMT": "2024-07-02 12:00:00"}),),
            )
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            off_row = conn.execute("SELECT start_time FROM activities WHERE external_id = 'legacy_off'").fetchone()
            gmt_row = conn.execute("SELECT start_time FROM activities WHERE external_id = 'legacy_gmt'").fetchone()
        assert off_row["start_time"] == "2024-07-01T10:30:00+00:00"
        assert gmt_row["start_time"] == "2024-07-02T12:00:00+00:00"


def test_e5_demo_route_put_clears_is_demo_and_migration_checks_coords(tmp_path: Path):
    client, db_mod = _make_client(tmp_path, seed_demo=True)
    with client:
        routes = client.get("/api/routes").json()
        assert len(routes) == 1
        demo_route = routes[0]

        # Editing the demo route via PUT must clear is_demo so clear-demo preserves it
        updated_payload = {
            "name": demo_route["name"],
            "description": "User edited",
            "activity_profile": demo_route["activity_profile"],
            "anchors": demo_route["anchors"],
            "segments": demo_route["segments"],
            "coordinates": demo_route["coordinates"],
            "distance_m": demo_route["distance_m"],
            "elevation_gain_m": demo_route["elevation_gain_m"],
            "elevation_loss_m": demo_route["elevation_loss_m"],
            "estimated_duration_sec": demo_route["estimated_duration_sec"],
        }
        r_put = client.put(f"/api/routes/{demo_route['id']}", json=updated_payload)
        assert r_put.status_code == 200
        # Restarting (re-running init_db) must NOT reclassify the user-edited route back to is_demo=1
        db_mod.init_db()
        client.post("/api/settings/clear-demo")
        remaining = client.get("/api/routes").json()
        assert any(r["id"] == demo_route["id"] for r in remaining)

        # Legacy migration (when marker not yet recorded) marks unmodified demo route as is_demo=1,
        # and leaves modified route with same name as is_demo=0
        from app.services.sample_data import DEMO_ROUTE_COORDS, DEMO_ROUTE_NAME

        with db_mod.get_conn() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = 'migration_demo_routes_v1'")
            conn.execute("DELETE FROM planned_routes")
            conn.execute(
                """
                INSERT INTO planned_routes (name, anchors_json, segments_json, coordinates_json, is_demo)
                VALUES (?, '[]', '[]', ?, 0)
                """,
                (DEMO_ROUTE_NAME, json.dumps(DEMO_ROUTE_COORDS)),
            )
            conn.execute(
                """
                INSERT INTO planned_routes (name, anchors_json, segments_json, coordinates_json, is_demo)
                VALUES (?, '[]', '[]', '[[10.0,60.0],[10.1,60.1]]', 0)
                """,
                (DEMO_ROUTE_NAME,),
            )
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            rows = conn.execute("SELECT coordinates_json, is_demo FROM planned_routes ORDER BY id ASC").fetchall()
        assert rows[0]["is_demo"] == 1
        assert rows[1]["is_demo"] == 0


def test_e6_data_mode_isolates_demo_and_personal_data(tmp_path: Path):
    client, db_mod = _make_client(tmp_path, seed_demo=False)
    with client:
        with db_mod.get_conn() as conn:
            db_mod.upsert_activity(
                conn,
                external_id="pers_1",
                source="garmin_api",
                device_name="Fenix",
                device_type="watch",
                name="Personal Hike",
                activity_type="hiking",
                start_time="2026-10-01T10:00:00+00:00",
                duration_sec=3600,
                distance_m=10000,
                has_gps=False,
            )

        # Personal mode shows only personal activity
        acts_p = client.get("/api/activities").json()
        assert [a["name"] for a in acts_p] == ["Personal Hike"]

        # Reset demo switches to demo mode -> shows ONLY demo activities & demo totals (no mixing!)
        client.post("/api/settings/reset-demo")
        st_demo = client.get("/api/settings/status").json()
        assert st_demo["data_mode"] == "demo"
        acts_d = client.get("/api/activities").json()
        assert len(acts_d) >= 4
        assert all(a["source"] == "demo" for a in acts_d)
        ov_d = client.get("/api/health/overview").json()
        assert all(a["source"] == "demo" for a in ov_d["recent_activities"])
        assert ov_d["activity_totals"]["count"] == len(acts_d)

        # Clear demo switches back to personal mode -> personal activity is back, zero demo data
        client.post("/api/settings/clear-demo")
        st_pers = client.get("/api/settings/status").json()
        assert st_pers["data_mode"] == "personal"
        acts_p2 = client.get("/api/activities").json()
        assert [a["name"] for a in acts_p2] == ["Personal Hike"]


def test_e7_fixed_drive_requires_device_xml_and_docker_usb_flag(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    from app.services import garmin_device

    # Fixed drive without GarminDevice.xml -> ignored
    fake_fixed_no_xml = tmp_path / "D_drive"
    (fake_fixed_no_xml / "Garmin" / "GPX").mkdir(parents=True)
    assert garmin_device._inspect_candidate_root(fake_fixed_no_xml, explicit=False, require_device_xml=True) is None

    # Fixed drive WITH GarminDevice.xml -> recognized
    (fake_fixed_no_xml / "Garmin" / "GarminDevice.xml").write_text(
        "<Device><Model><Description>Alpha 300i</Description></Model></Device>",
        encoding="utf-8",
    )
    found = garmin_device._inspect_candidate_root(fake_fixed_no_xml, explicit=False, require_device_xml=True)
    assert found is not None
    assert found["name"] == "Alpha 300i"

    # Docker environment reports usb_supported=False and reason=DOCKER_NO_USB
    with client:
        with (
            patch("app.services.garmin_device._candidate_mount_roots", return_value=[]),
            patch("app.routers.routes.is_running_in_docker", return_value=True),
        ):
            r = client.get("/api/routes/garmin-devices")
            assert r.status_code == 200
            data = r.json()
            assert data["usb_supported"] is False
            assert data["usb_unavailable_reason"] == "DOCKER_NO_USB"


def test_e9_correct_activity_warns_when_track_replaced_concurrently(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>RaceTrack</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100</ele><time>2026-10-01T10:00:00Z</time></trkpt>
  <trkpt lat="60.11" lon="10.11"><ele>120</ele><time>2026-10-01T10:05:00Z</time></trkpt>
</trkseg></trk></gpx>"""

    with client:
        act_id = client.post("/api/activities/upload", files={"file": ("race.gpx", gpx, "application/gpx+xml")}).json()["id"]

        async def replace_tracks_mid_flight(pts, skip_indices=None):
            # Simulate a concurrent sync replacing activity_tracks with new IDs
            with db_mod.get_conn() as conn:
                db_mod.replace_own_activity_tracks(
                    conn,
                    act_id,
                    [{"track_name": "Replaced", "track_role": "primary", "color": "#22c55e", "points": pts, "waypoints": [], "stats": {}}],
                )
            return pts, 20.0, 0.0, "kartverket"

        with patch("app.routers.activities.correct_track_elevations", side_effect=replace_tracks_mid_flight):
            r = client.post(
                f"/api/activities/{act_id}/correct",
                json={"correct_elevation": True, "position_mode": "none"},
            )
            assert r.status_code == 200
            codes = {m["code"] for m in r.json()["messages"] if isinstance(m, dict)}
            assert "TRACK_REPLACED_DURING_CORRECTION" in codes
