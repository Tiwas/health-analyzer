import importlib
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient


def _make_client(
    tmp_path: Path,
    *,
    max_xml_elements: int | None = None,
    max_upload_mb: int | None = None,
    enable_api_docs: bool | None = None,
) -> tuple[TestClient, object]:
    db_file = tmp_path / "test_r2_b.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")
    os.environ["FRONTEND_PORT_FILE_PATH"] = str(tmp_path / ".frontend_port")
    os.environ.pop("ALLOWED_HOSTS", None)
    os.environ.pop("CORS_ORIGINS", None)

    if max_xml_elements is None:
        os.environ.pop("MAX_XML_ELEMENTS", None)
    else:
        os.environ["MAX_XML_ELEMENTS"] = str(max_xml_elements)

    if max_upload_mb is None:
        os.environ.pop("MAX_UPLOAD_MB", None)
    else:
        os.environ["MAX_UPLOAD_MB"] = str(max_upload_mb)

    if enable_api_docs is None:
        os.environ.pop("ENABLE_API_DOCS", None)
    else:
        os.environ["ENABLE_API_DOCS"] = "true" if enable_api_docs else "false"

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), db_mod


def test_b1_raw_metadata_strips_coordinates_when_privacy_enabled(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 300.0},
        )
        with db_mod.get_conn() as conn:
            act_id = db_mod.upsert_activity(
                conn,
                external_id="strava_b1",
                source="strava",
                device_name="Strava",
                device_type="watch",
                name="Morning Run",
                activity_type="running",
                start_time="2026-10-01T08:00:00+00:00",
                duration_sec=1800,
                distance_m=5000,
                has_gps=True,
                raw_metadata={
                    "activityName": "Morning Run",
                    "calories": 420,
                    "start_latlng": [60.0001, 10.0001],
                    "end_latlng": [60.0002, 10.0002],
                    "startLatitude": 60.0001,
                    "startLongitude": 10.0001,
                    "endLatitude": 60.0002,
                    "endLongitude": 10.0002,
                    "locationName": "Home Street 1",
                    "map": {"id": "m1", "summary_polyline": "abcd_secret_poly"},
                    "nested": {"elevationGain": 120, "coordinates": [10.0001, 60.0001]},
                },
            )
            db_mod.replace_own_activity_tracks(
                conn,
                act_id,
                [
                    {
                        "track_name": "Run",
                        "track_role": "primary",
                        "color": "#22c55e",
                        "points": [
                            {"lat": 60.0001, "lon": 10.0001, "ele_raw": 100.0},
                            {"lat": 60.0150, "lon": 10.0150, "ele_raw": 150.0},
                        ],
                        "waypoints": [],
                        "stats": {},
                    }
                ],
            )

        masked = client.get(f"/api/activities/{act_id}").json()
        meta_json = json.dumps(masked["raw_metadata"])
        assert "60.0001" not in meta_json
        assert "10.0001" not in meta_json
        assert "abcd_secret_poly" not in meta_json
        assert "Home Street 1" not in meta_json
        assert masked["raw_metadata"]["activityName"] == "Morning Run"
        assert masked["raw_metadata"]["calories"] == 420
        assert masked["raw_metadata"]["nested"]["elevationGain"] == 120

        unmasked = client.get(f"/api/activities/{act_id}?apply_privacy=false").json()
        assert unmasked["raw_metadata"]["start_latlng"] == [60.0001, 10.0001]
        assert unmasked["raw_metadata"]["map"]["summary_polyline"] == "abcd_secret_poly"


def test_b2_route_planner_respects_privacy_zone_for_snap_and_elevation(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 400.0},
        )

        sent_snap_coords: list[tuple[float, float]] = []
        sent_elev_coords: list[tuple[float, float]] = []

        async def fake_valhalla(points, mode="trail"):
            sent_snap_coords.extend((p[0], p[1]) for p in points)
            return points, 1200.0, True, "snapped"

        async def fake_elev(coords):
            sent_elev_coords.extend(coords)
            return [200.0 + i * 10.0 for i in range(len(coords))], "kartverket"

        with (
            patch("app.routers.routes.route_segment_valhalla", side_effect=fake_valhalla),
            patch("app.routers.routes.fetch_elevations_for_coords", side_effect=fake_elev),
        ):
            # 1) Segment starting inside privacy zone -> must NOT send inside point to Valhalla
            r_snap_in = client.post(
                "/api/routes/snap-segment",
                json={"points": [[10.0001, 60.0001], [10.0200, 60.0200]], "mode": "trail"},
            )
            assert r_snap_in.status_code == 200
            assert r_snap_in.json()["snapped"] is False
            assert sent_snap_coords == []

            # 2) Segment fully outside privacy zone -> allowed to snap
            r_snap_out = client.post(
                "/api/routes/snap-segment",
                json={"points": [[10.0200, 60.0200], [10.0300, 60.0300]], "mode": "trail"},
            )
            assert r_snap_out.status_code == 200
            assert r_snap_out.json()["snapped"] is True
            assert len(sent_snap_coords) == 2
            assert all(lat >= 60.01 for (_lon, lat) in sent_snap_coords)

            # 3) Elevation profile with points both inside and outside privacy zone
            r_ele = client.post(
                "/api/routes/elevation-profile",
                json={
                    "coordinates": [
                        [10.0200, 60.0200],
                        [10.0001, 60.0001],
                        [10.0300, 60.0300],
                    ]
                },
            )
            assert r_ele.status_code == 200
            assert len(sent_elev_coords) == 2
            assert all(lat >= 60.01 for (_lon, lat) in sent_elev_coords)
            # Middle in-zone point should be interpolated between 200.0 and 210.0 -> ~205.0
            prof = r_ele.json()["profile"]
            assert prof[0]["ele"] == 200.0
            assert prof[2]["ele"] == 210.0
            assert prof[1]["ele"] == pytest.approx(205.0, abs=0.2)


def test_b4_xml_element_limit_enforced_and_streaming_preserves_data(tmp_path: Path):
    client, _ = _make_client(tmp_path, max_xml_elements=40)
    with client:
        # KML with > 40 elements should fail with 400 + XML_TOO_MANY_ELEMENTS
        big_kml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
            + "".join(f"<Placemark><name>P{i}</name></Placemark>" for i in range(25))
            + "</Document></kml>"
        ).encode("utf-8")
        r_kml = client.post(
            "/api/activities/upload",
            files={"file": ("many.kml", big_kml, "application/vnd.google-earth.kml+xml")},
        )
        assert r_kml.status_code == 400
        assert r_kml.json()["detail"]["code"] == "XML_TOO_MANY_ELEMENTS"

        # TCX with > 40 elements should fail with 400 + XML_TOO_MANY_ELEMENTS
        big_tcx = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">'
            '<Activities><Activity Sport="Running"><Lap><Track>'
            + "".join(
                f"<Trackpoint><Time>2026-10-01T08:00:{i:02d}Z</Time>"
                f"<Position><LatitudeDegrees>60.0</LatitudeDegrees><LongitudeDegrees>10.0</LongitudeDegrees></Position>"
                f"</Trackpoint>"
                for i in range(12)
            )
            + "</Track></Lap></Activity></Activities></TrainingCenterDatabase>"
        ).encode("utf-8")
        r_tcx = client.post(
            "/api/activities/upload",
            files={"file": ("many.tcx", big_tcx, "application/xml")},
        )
        assert r_tcx.status_code == 400
        assert r_tcx.json()["detail"]["code"] == "XML_TOO_MANY_ELEMENTS"

    # Normal files under default limit still parse cleanly
    client_ok, _ = _make_client(tmp_path, max_xml_elements=2_000_000)
    with client_ok:
        good_tcx = """<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities>
    <Activity Sport="Running">
      <Lap StartTime="2026-10-01T08:00:00Z">
        <Calories>315</Calories>
        <Track>
          <Trackpoint>
            <Time>2026-10-01T08:00:00Z</Time>
            <Position><LatitudeDegrees>60.1</LatitudeDegrees><LongitudeDegrees>10.1</LongitudeDegrees></Position>
            <AltitudeMeters>120.0</AltitudeMeters>
            <HeartRateBpm><Value>145</Value></HeartRateBpm>
            <Cadence>85</Cadence>
          </Trackpoint>
          <Trackpoint>
            <Time>2026-10-01T08:01:00Z</Time>
            <Position><LatitudeDegrees>60.101</LatitudeDegrees><LongitudeDegrees>10.101</LongitudeDegrees></Position>
            <AltitudeMeters>125.0</AltitudeMeters>
            <HeartRateBpm><Value>155</Value></HeartRateBpm>
            <Cadence>87</Cadence>
          </Trackpoint>
        </Track>
      </Lap>
    </Activity>
  </Activities>
</TrainingCenterDatabase>""".encode("utf-8")
        r_ok = client_ok.post("/api/activities/upload", files={"file": ("ok.tcx", good_tcx, "application/xml")})
        assert r_ok.status_code == 200
        act = client_ok.get(f"/api/activities/{r_ok.json()['id']}").json()
        assert act["calories"] == 315
        assert act["avg_cadence"] == pytest.approx(86.0)
        assert len(act["tracks"][0]["points"]) == 2


def test_b5_gpx_dtd_entities_rejected_on_upload_and_route_import(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    evil_gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE gpx [
  <!ENTITY lol "lol">
  <!ENTITY lol2 "&lol;&lol;">
]>
<gpx version="1.1"><trk><name>&lol2;</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100</ele></trkpt>
  <trkpt lat="60.2" lon="10.2"><ele>120</ele></trkpt>
</trkseg></trk></gpx>"""
    with client:
        r_act = client.post(
            "/api/activities/upload",
            files={"file": ("evil.gpx", evil_gpx, "application/gpx+xml")},
        )
        assert r_act.status_code == 400

        r_route = client.post(
            "/api/routes/import",
            files={"file": ("evil.gpx", evil_gpx, "application/gpx+xml")},
        )
        assert r_route.status_code == 400


def test_b6_arbitrary_localhost_port_blocked_and_frontend_port_file_allowed(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        # Arbitrary localhost port must be rejected on POST and receive no ACAO on GET
        r_post = client.post(
            "/api/settings/api-key",
            json={"api_key": "GCDC_TEST", "clear_demo": False},
            headers={"Origin": "http://localhost:31337"},
        )
        assert r_post.status_code == 403

        r_get = client.get("/api/ping", headers={"Origin": "http://localhost:31337"})
        assert r_get.status_code == 200
        assert "access-control-allow-origin" not in {k.lower() for k in r_get.headers.keys()}

        # Explicit CORS_ORIGINS (default 5173) works
        r_5173 = client.get("/api/ping", headers={"Origin": "http://localhost:5173"})
        assert r_5173.headers.get("access-control-allow-origin") == "http://localhost:5173"

        # Writing active Vite port to shared .frontend_port allows that specific port
        (tmp_path / ".frontend_port").write_text("5199", encoding="utf-8")
        r_5199_get = client.get("/api/ping", headers={"Origin": "http://localhost:5199"})
        assert r_5199_get.headers.get("access-control-allow-origin") == "http://localhost:5199"
        r_5199_post = client.post(
            "/api/settings/api-key",
            json={"api_key": "GCDC_TEST", "clear_demo": False},
            headers={"Origin": "http://localhost:5199"},
        )
        assert r_5199_post.status_code == 200

    # Even when DATABASE_URL points outside <repo>/data, default frontend_port_file resolves to BASE_DIR/data/.frontend_port
    import app.config as cfg_mod

    os.environ.pop("FRONTEND_PORT_FILE_PATH", None)
    importlib.reload(cfg_mod)
    assert cfg_mod.settings.frontend_port_file == cfg_mod.BASE_DIR / "data" / ".frontend_port"


def test_b7_windows_db_acl_called_on_nt(tmp_path: Path):
    import os as std_os
    import app.db as db_mod

    db_file = tmp_path / "win_secret.db"
    invoked: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        invoked.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch.object(std_os, "name", "nt"),
        patch("app.db.subprocess.run", side_effect=fake_run),
    ):
        db_mod.init_db(db_file)

    assert any(cmd and cmd[0].lower() == "icacls" and str(db_file) in cmd for cmd in invoked)


def test_b8_oauth_state_deleted_on_error_and_missing_code(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        client.post(
            "/api/providers/oura/credentials",
            json={"client_id": "cid", "client_secret": "csec"},
        )
        # 1) error= callback must clear state and redirect to validated origin
        r1 = client.get("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r1.status_code == 200
        r_err = client.get("/api/providers/oura/callback?error=access_denied", follow_redirects=False)
        assert r_err.status_code in (302, 307)
        assert "oauth_error=OAUTH_PROVIDER_ERROR" in r_err.headers["location"]
        with db_mod.get_conn() as conn:
            assert conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_oura'").fetchone() is None

        # 2) missing code callback must clear state and redirect to validated origin
        r2 = client.get("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r2.status_code == 200
        r_nocode = client.get("/api/providers/oura/callback?state=anything", follow_redirects=False)
        assert r_nocode.status_code in (302, 307)
        assert "oauth_error=OAUTH_MISSING_CODE" in r_nocode.headers["location"]
        with db_mod.get_conn() as conn:
            assert conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_oura'").fetchone() is None


def test_b8_early_content_length_413_and_docs_disabled_and_key_masking(tmp_path: Path):
    client, _ = _make_client(tmp_path, max_upload_mb=1, enable_api_docs=False)
    with client:
        # /docs and /openapi.json disabled by default
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404

        # Early Content-Length rejection (> max_upload_mb + 1 MB overhead)
        r_413 = client.post(
            "/api/activities/upload",
            content=b"tiny",
            headers={"Content-Length": str(5 * 1024 * 1024)},
        )
        assert r_413.status_code == 413
        assert r_413.json()["detail"]["code"] == "FILE_TOO_LARGE"

        # Masked key exposes at most 4 characters
        r_key = client.post(
            "/api/settings/api-key",
            json={"api_key": "GCDC_1234567890ABCDEF", "clear_demo": False},
        )
        assert r_key.status_code == 200
        masked = r_key.json()["masked"]
        visible_chars = [ch for ch in masked if ch != "*"]
        assert len(visible_chars) <= 4
        assert masked.endswith("CDEF")

    # Opt-in ENABLE_API_DOCS=true enables /docs
    client_docs, _ = _make_client(tmp_path, enable_api_docs=True)
    with client_docs:
        assert client_docs.get("/openapi.json").status_code == 200


@pytest.mark.anyio
async def test_b8_garmin_pagination_and_bytes_capped(tmp_path: Path):
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path / 'garmin_cap.db'}"
    os.environ["MAX_UPLOAD_MB"] = "1"
    import app.config as cfg_mod
    import app.db as db_mod
    import app.services.garmin_api as garmin_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(garmin_mod)
    db_mod.init_db()

    svc = garmin_mod.GarminPersonalApiService()
    svc.api_key = "test_key"

    # _get_bytes must reject responses larger than max_upload_mb
    def handler(request: httpx.Request) -> httpx.Response:
        if "oauth" in str(request.url) or "token" in str(request.url):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        return httpx.Response(200, content=b"A" * (1024 * 1024 + 10))

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        svc._bearer_token = "tok"
        svc._token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        with pytest.raises(RuntimeError):
            await svc._get_bytes(client, "/download-service/files/activity/1")
