import importlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient


def test_a1_auto_switch_data_mode_toggle_and_routes_filter(make_app_client):
    client, _ = make_app_client(seed_demo=True)
    gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>My Personal Run</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100</ele><time>2026-10-01T08:00:00Z</time></trkpt>
  <trkpt lat="60.11" lon="10.11"><ele>120</ele><time>2026-10-01T08:05:00Z</time></trkpt>
</trkseg></trk></gpx>"""

    with client:
        # Initially in demo mode: only demo route visible
        assert client.get("/api/settings/status").json()["data_mode"] == "demo"
        demo_routes = client.get("/api/routes").json()
        assert len(demo_routes) == 1

        # Upload personal GPX while in demo mode -> auto-switches to personal mode with structured notice
        r_up = client.post("/api/activities/upload", files={"file": ("mine.gpx", gpx, "application/gpx+xml")})
        assert r_up.status_code == 200
        up_data = r_up.json()
        assert any(isinstance(w, dict) and w.get("code") == "AUTO_SWITCHED_TO_PERSONAL_MODE" for w in up_data.get("warnings", []))

        st_after = client.get("/api/settings/status").json()
        assert st_after["data_mode"] == "personal"
        assert st_after["activities_count"] == 1
        acts = client.get("/api/activities").json()
        assert [a["name"] for a in acts] == ["My Personal Run"]

        # In personal mode, demo routes are hidden; creating a user route shows only user route
        assert client.get("/api/routes").json() == []
        r_cr = client.post(
            "/api/routes",
            json={
                "name": "My Route",
                "description": "",
                "activity_profile": "trail",
                "anchors": [{"id": "a1", "lat": 60.0, "lon": 10.0, "label": "S"}, {"id": "a2", "lat": 60.01, "lon": 10.01, "label": "E"}],
                "segments": [],
                "coordinates": [[10.0, 60.0], [10.01, 60.01]],
                "distance_m": 1200,
                "elevation_gain_m": 20,
                "elevation_loss_m": 10,
                "estimated_duration_sec": 600,
            },
        )
        assert r_cr.status_code == 200
        assert [r["name"] for r in client.get("/api/routes").json()] == ["My Route"]

        # Explicit PUT /api/settings/data-mode toggles back to demo without deleting personal data
        r_demo = client.put("/api/settings/data-mode", json={"mode": "demo"})
        assert r_demo.status_code == 200
        assert r_demo.json()["data_mode"] == "demo"
        assert all(a["source"] == "demo" for a in client.get("/api/activities").json())
        demo_r_names = [r["name"] for r in client.get("/api/routes").json()]
        assert "My Route" not in demo_r_names
        assert len(demo_r_names) == 1

        # Toggle back to personal -> personal activity & route still intact
        r_pers = client.put("/api/settings/data-mode", json={"mode": "personal"})
        assert r_pers.status_code == 200
        assert [a["name"] for a in client.get("/api/activities").json()] == ["My Personal Run"]
        assert [r["name"] for r in client.get("/api/routes").json()] == ["My Route"]

        # Saving a new route while in demo mode auto-switches to personal mode so the route stays visible
        client.put("/api/settings/data-mode", json={"mode": "demo"})
        assert client.get("/api/settings/status").json()["data_mode"] == "demo"
        r_new = client.post(
            "/api/routes",
            json={
                "name": "Fresh Route From Demo",
                "description": "",
                "activity_profile": "trail",
                "anchors": [
                    {"id": "a1", "lat": 60.0, "lon": 10.0, "label": "S"},
                    {"id": "a2", "lat": 60.01, "lon": 10.01, "label": "E"},
                ],
                "segments": [],
                "coordinates": [[10.0, 60.0], [10.01, 60.01]],
                "distance_m": 1200,
                "elevation_gain_m": 20,
                "elevation_loss_m": 10,
                "estimated_duration_sec": 600,
            },
        )
        assert r_new.status_code == 200
        assert any(
            isinstance(w, dict) and w.get("code") == "AUTO_SWITCHED_TO_PERSONAL_MODE"
            for w in r_new.json().get("warnings", [])
        )
        assert client.get("/api/settings/status").json()["data_mode"] == "personal"
        assert any(r["name"] == "Fresh Route From Demo" for r in client.get("/api/routes").json())

        # Editing the demo route while in demo mode also auto-switches to personal mode so it stays visible
        client.put("/api/settings/data-mode", json={"mode": "demo"})
        demo_route = client.get("/api/routes").json()[0]
        r_upd = client.put(
            f"/api/routes/{demo_route['id']}",
            json={
                "name": "Edited Demo Route",
                "description": "Customized",
                "activity_profile": demo_route["activity_profile"],
                "anchors": demo_route["anchors"],
                "segments": demo_route["segments"],
                "coordinates": demo_route["coordinates"],
                "distance_m": demo_route["distance_m"],
                "elevation_gain_m": demo_route["elevation_gain_m"],
                "elevation_loss_m": demo_route["elevation_loss_m"],
                "estimated_duration_sec": demo_route["estimated_duration_sec"],
            },
        )
        assert r_upd.status_code == 200
        assert any(
            isinstance(w, dict) and w.get("code") == "AUTO_SWITCHED_TO_PERSONAL_MODE"
            for w in r_upd.json().get("warnings", [])
        )
        assert client.get("/api/settings/status").json()["data_mode"] == "personal"
        assert any(r["name"] == "Edited Demo Route" for r in client.get("/api/routes").json())


@pytest.mark.anyio
async def test_a1_garmin_detailed_sleep_only_switches_demo_to_personal(make_app_client):
    client, _ = make_app_client(seed_demo=True)
    with client:
        from datetime import datetime, timedelta, timezone
        from app.services.garmin_api import GarminPersonalApiService

        assert client.get("/api/settings/status").json()["data_mode"] == "demo"
        svc = GarminPersonalApiService(api_key="fake-key")
        svc._bearer_token = "tok"
        svc._token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/sleep-service/sleep/dailySleep"):
                return httpx.Response(
                    200,
                    json={
                        "dailySleepDTO": {
                            "sleepTimeSeconds": 27000,
                            "deepSleepSeconds": 5400,
                            "lightSleepSeconds": 15000,
                            "remSleepSeconds": 6000,
                            "awakeSleepSeconds": 600,
                        }
                    },
                )
            return httpx.Response(204)

        orig_async_client = httpx.AsyncClient

        def fake_async_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return orig_async_client(*args, **kwargs)

        with patch("app.services.garmin_api.httpx.AsyncClient", side_effect=fake_async_client):
            summary = await svc.sync_recent_data(days_back=1, include_fit_files=False)

        assert summary["sleep_days_synced"] >= 1
        assert any(
            isinstance(w, dict) and w.get("code") == "AUTO_SWITCHED_TO_PERSONAL_MODE"
            for w in summary.get("warnings", [])
        )
        assert client.get("/api/settings/status").json()["data_mode"] == "personal"
        sleep_rows = client.get("/api/health/sleep?days=7").json()
        assert len(sleep_rows) >= 1
        assert all(s["source"] == "garmin_api" for s in sleep_rows)


def test_a2_route_planner_privacy_zone_without_home_coords(make_app_client):
    client, _ = make_app_client()
    with client:
        # Enable privacy zone WITHOUT home_lat/home_lon
        client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": None, "home_lon": None, "radius_m": 400.0},
        )

        sent_elev: list[tuple[float, float]] = []
        sent_snap: list[tuple[float, float]] = []

        async def fake_elev(coords):
            sent_elev.extend(coords)
            return [200.0 for _ in coords], "kartverket"

        async def fake_snap(points, mode="trail"):
            sent_snap.extend((p[0], p[1]) for p in points)
            return points, 1000.0, True, {"code": "SEGMENT_SNAPPED", "message": "Snapped"}

        with (
            patch("app.routers.routes.fetch_elevations_for_coords", side_effect=fake_elev),
            patch("app.routers.routes.route_segment_valhalla", side_effect=fake_snap),
        ):
            # Elevation profile: start (60.000, 10.000) and end (60.050, 10.050) must be excluded
            r_ele = client.post(
                "/api/routes/elevation-profile",
                json={
                    "coordinates": [
                        [10.0000, 60.0000],
                        [10.0010, 60.0010],  # ~124 m from start -> inside 400m
                        [10.0250, 60.0250],  # far middle -> outside
                        [10.0490, 60.0490],  # ~124 m from end -> inside 400m
                        [10.0500, 60.0500],
                    ]
                },
            )
            assert r_ele.status_code == 200
            assert sent_elev == [(10.0250, 60.0250)]

            # Snap-segment near route_start must NOT send start coords to Valhalla
            r_snap_start = client.post(
                "/api/routes/snap-segment",
                json={
                    "points": [[10.0000, 60.0000], [10.0250, 60.0250]],
                    "mode": "trail",
                    "route_start": [10.0000, 60.0000],
                    "route_end": [10.0500, 60.0500],
                },
            )
            assert r_snap_start.status_code == 200
            assert r_snap_start.json()["snapped"] is False
            assert sent_snap == []

            # Snap-segment in middle far from route_start & route_end -> allowed
            r_snap_mid = client.post(
                "/api/routes/snap-segment",
                json={
                    "points": [[10.0200, 60.0200], [10.0300, 60.0300]],
                    "mode": "trail",
                    "route_start": [10.0000, 60.0000],
                    "route_end": [10.0500, 60.0500],
                },
            )
            assert r_snap_mid.status_code == 200
            assert r_snap_mid.json()["snapped"] is True
            assert len(sent_snap) == 2


def test_a3_privacy_zone_jitter_and_rezeroed_dist(make_app_client):
    client, db_mod = make_app_client()
    from app.services.geo import haversine_m

    with client:
        client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 300.0},
        )

        # Create 5 activities going straight north in 10m steps from home (0m .. 700m)
        ids: list[int] = []
        pts = [
            {
                "lat": round(60.0 + (i * 10.0) / 111320.0, 7),
                "lon": 10.0,
                "ele_raw": 100.0,
                "dist_m": float(i * 10),
                "time": f"2026-10-01T08:{i // 60:02d}:{i % 60:02d}+00:00",
            }
            for i in range(71)
        ]
        with db_mod.get_conn() as conn:
            for k in range(5):
                aid = db_mod.upsert_activity(
                    conn,
                    external_id=f"jitter_{k}",
                    source="garmin_api",
                    device_name="Fenix",
                    device_type="watch",
                    name=f"Run {k}",
                    activity_type="running",
                    start_time=f"2026-10-0{k + 1}T08:00:00+00:00",
                    duration_sec=600,
                    distance_m=700,
                    has_gps=True,
                )
                db_mod.replace_own_activity_tracks(
                    conn,
                    aid,
                    [{"track_name": "Run", "track_role": "primary", "color": "#22c55e", "points": pts, "waypoints": [], "stats": {}}],
                )
                ids.append(aid)

        first_distances: list[float] = []
        for aid in ids:
            d1 = client.get(f"/api/activities/{aid}").json()
            d2 = client.get(f"/api/activities/{aid}").json()
            p1 = d1["tracks"][0]["points"][0]
            p2 = d2["tracks"][0]["points"][0]
            # Stable across repeated requests for the same activity
            assert p1["lat"] == p2["lat"]
            # First visible point's dist_m must be re-zeroed to 0.0
            assert p1["dist_m"] == 0.0
            dist_from_home = haversine_m(60.0, 10.0, p1["lat"], p1["lon"])
            assert 300.0 <= dist_from_home <= 640.0
            first_distances.append(round(dist_from_home, 1))

        # Across 5 distinct activities, jitter must not place every cutoff at the exact same radius
        assert len(set(first_distances)) > 1


def test_a4_rescan_fixes_legacy_file_source_without_touching_api_sources(make_app_client, tmp_path: Path):
    client, db_mod = make_app_client()
    tcx = b"""<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities><Activity Sport="Running"><Lap StartTime="2026-10-01T08:00:00Z">
    <Calories>250</Calories>
    <Track>
      <Trackpoint><Time>2026-10-01T08:00:00Z</Time><Position><LatitudeDegrees>60.1</LatitudeDegrees><LongitudeDegrees>10.1</LongitudeDegrees></Position></Trackpoint>
      <Trackpoint><Time>2026-10-01T08:01:00Z</Time><Position><LatitudeDegrees>60.102</LatitudeDegrees><LongitudeDegrees>10.102</LongitudeDegrees></Position></Trackpoint>
    </Track>
  </Lap></Activity></Activities>
</TrainingCenterDatabase>"""

    alpha_dir = tmp_path / "alpha"
    alpha_dir.mkdir(parents=True, exist_ok=True)
    (alpha_dir / "polar_run.tcx").write_bytes(tcx)
    (alpha_dir / "strava_named.tcx").write_bytes(tcx)

    with client:
        with db_mod.get_conn() as conn:
            # Legacy file row stored with wrong source='alpha_gpx'
            db_mod.upsert_activity(
                conn,
                external_id="folder_polar_run.tcx",
                source="alpha_gpx",
                device_name="Old",
                device_type="watch",
                name="Polar Run",
                activity_type="running",
                start_time="2026-10-01T08:00:00+00:00",
                duration_sec=60,
                distance_m=100,
                has_gps=True,
            )
            # API row sharing external_id pattern must NOT have source changed by folder rescan
            db_mod.upsert_activity(
                conn,
                external_id="folder_strava_named.tcx",
                source="strava",
                device_name="Strava",
                device_type="watch",
                name="Strava Run",
                activity_type="running",
                start_time="2026-10-01T08:00:00+00:00",
                duration_sec=60,
                distance_m=100,
                has_gps=True,
            )

        r_scan = client.post("/api/settings/scan-alpha-folder?force=true")
        assert r_scan.status_code == 200

        with db_mod.get_conn() as conn:
            polar = conn.execute("SELECT source FROM activities WHERE external_id = 'folder_polar_run.tcx'").fetchone()
            strava = conn.execute("SELECT source FROM activities WHERE external_id = 'folder_strava_named.tcx'").fetchone()
        assert polar["source"] == "manual_upload"
        assert strava["source"] == "strava"


@pytest.mark.anyio
async def test_a5_legacy_step_goal_default_removed_and_oura_step_goal_null(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "legacy_step_goal.db"
    # Create legacy daily_health table WITH composite PK AND DEFAULT 10000
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE daily_health (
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
        INSERT INTO daily_health (date, source, steps) VALUES ('2026-10-01', 'oura', 7200);
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("SEED_DEMO_DATA", "false")
    monkeypatch.setenv("ALPHA_IMPORT_DIR", str(tmp_path / "alpha"))
    monkeypatch.setenv("FRONTEND_PORT_FILE_PATH", str(tmp_path / ".frontend_port"))

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)

    client = TestClient(main_mod.app, base_url="http://localhost")
    with client:
        # Legacy oura row must have been migrated to step_goal=NULL
        with db_mod.get_conn() as c:
            legacy_row = c.execute("SELECT step_goal FROM daily_health WHERE date = '2026-10-01' AND source = 'oura'").fetchone()
            assert legacy_row["step_goal"] is None

        # New Oura sync must also store step_goal=NULL
        from app.services.providers import _sync_oura

        today_s = date.today().isoformat()

        def handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "daily_activity" in u:
                return httpx.Response(200, json={"data": [{"day": today_s, "steps": 8100, "active_calories": 400}]})
            return httpx.Response(200, json={"data": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as ac:
            await _sync_oura(ac, "tok", today_s, today_s)

        days = client.get("/api/health/daily?days=7").json()
        today_row = next(d for d in days if d["date"] == today_s)
        assert today_row["steps"] == 8100
        assert today_row["step_goal"] is None

        # Garmin _merge_range_health must NOT invent 10000 when stepGoal is absent
        from app.services.garmin_api import GarminPersonalApiService

        daily_map: dict[str, dict] = {}
        GarminPersonalApiService._merge_range_health(
            [{"calendarDate": today_s, "totalSteps": 5000}],
            "steps",
            lambda d: daily_map.setdefault(d, {"date": d, "source": "garmin_api"}),
        )
        assert daily_map[today_s].get("step_goal") is None


def test_a6_oauth_token_exchange_failure_redirects_with_code(make_app_client):
    client, _ = make_app_client()
    with client:
        client.post("/api/providers/oura/credentials", json={"client_id": "cid", "client_secret": "csec"})
        r_auth = client.get("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r_auth.status_code == 200
        from urllib.parse import parse_qs, urlparse

        state = parse_qs(urlparse(r_auth.json()["authorize_url"]).query)["state"][0]

        async def fail_post(self, url, data=None, **kwargs):
            req = httpx.Request("POST", url)
            return httpx.Response(400, json={"error": "invalid_grant"}, request=req)

        with patch("app.services.providers.httpx.AsyncClient.post", new=fail_post):
            r_cb = client.get(
                f"/api/providers/oura/callback?code=badcode&state={state}",
                follow_redirects=False,
            )
            assert r_cb.status_code in (302, 307)
            assert r_cb.headers["location"] == "http://localhost:5173/?oauth_error=OAUTH_TOKEN_EXCHANGE_FAILED&provider=oura"

    repo_root = Path(__file__).resolve().parents[2]
    for loc in ("en.ts", "nb.ts"):
        txt = (repo_root / "frontend" / "src" / "i18n" / "locales" / loc).read_text(encoding="utf-8")
        assert "OAUTH_TOKEN_EXCHANGE_FAILED:" in txt


def test_a8_docker_compose_uses_configurable_uid_gid():
    repo_root = Path(__file__).resolve().parents[2]
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "${APP_UID:-10001}:${APP_GID:-10001}" in compose
    assert 'user: "${APP_UID:-10001}:${APP_GID:-10001}"' in compose or "user: ${APP_UID:-10001}:${APP_GID:-10001}" in compose
    env_ex = (repo_root / ".env.example").read_text(encoding="utf-8")
    assert "APP_UID=" in env_ex and "APP_GID=" in env_ex


def test_a9_gpx_export_handles_non_latin1_route_names(make_app_client):
    client, _ = make_app_client()
    route_payload = {
        "name": "富士山",
        "description": "Mt Fuji",
        "activity_profile": "trail",
        "anchors": [
            {"id": "a1", "lat": 35.3606, "lon": 138.7274, "label": "Start"},
            {"id": "a2", "lat": 35.3650, "lon": 138.7310, "label": "Top"},
        ],
        "segments": [],
        "coordinates": [[138.7274, 35.3606, 3200], [138.7310, 35.3650, 3776]],
        "distance_m": 600,
        "elevation_gain_m": 576,
        "elevation_loss_m": 0,
        "estimated_duration_sec": 1800,
    }
    with client:
        r_prev = client.post("/api/routes/export-preview-gpx", json=route_payload)
        assert r_prev.status_code == 200
        cd_prev = r_prev.headers["content-disposition"]
        assert 'filename="route.gpx"' in cd_prev
        assert "filename*=UTF-8''" in cd_prev

        rid = client.post("/api/routes", json=route_payload).json()["id"]
        r_saved = client.get(f"/api/routes/{rid}/export.gpx")
        assert r_saved.status_code == 200
        cd_saved = r_saved.headers["content-disposition"]
        assert 'filename="route.gpx"' in cd_saved
        assert "filename*=UTF-8''" in cd_saved
