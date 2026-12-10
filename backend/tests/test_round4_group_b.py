from __future__ import annotations

import json


def test_b1_oauth_invalid_state_redirects_and_missing_state_hides_exception_details(make_app_client):
    client, db_mod = make_app_client()
    with client:
        client.post(
            "/api/providers/oura/credentials",
            json={"client_id": "cid", "client_secret": "csec"},
        )

        # 1) Invalid state when stored state has allowed origin -> 307 redirect with OAUTH_STATE_INVALID
        r_auth = client.post("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r_auth.status_code == 200
        r_bad = client.get(
            "/api/providers/oura/callback?code=abc&state=wrongstate",
            follow_redirects=False,
        )
        assert r_bad.status_code in (302, 307)
        assert r_bad.headers["location"] == "http://localhost:5173/?oauth_error=OAUTH_STATE_INVALID&provider=oura"

        # 2) Missing state -> 400 HTML with fixed message (no internal exception details)
        with db_mod.get_conn() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = 'oauth_state_oura'")
        r_missing = client.get(
            "/api/providers/oura/callback?code=abc&state=nonexistent",
            follow_redirects=False,
        )
        assert r_missing.status_code == 400
        assert "Missing or expired OAuth state" not in r_missing.text
        assert "Could not complete sign-in for oura." in r_missing.text

        # 3) Unexpected exception during callback does not leak str(exc) in HTML
        from unittest.mock import patch

        with patch("app.routers.providers.exchange_oauth_code", side_effect=RuntimeError("INTERNAL_SECRET_BOOM")):
            r_err = client.get("/api/providers/oura/callback?code=abc&state=any", follow_redirects=False)
        assert r_err.status_code == 400
        assert "INTERNAL_SECRET_BOOM" not in r_err.text


def test_b2_auto_switch_respects_manual_toggle_and_demo_route_put_preserves_is_demo(make_app_client):
    client, db_mod = make_app_client(seed_demo=True)
    gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Upload Run</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100</ele><time>2026-10-01T08:00:00Z</time></trkpt>
  <trkpt lat="60.11" lon="10.11"><ele>100</ele><time>2026-10-01T08:05:00Z</time></trkpt>
</trkseg></trk></gpx>"""

    with client:
        # 1) Editing a demo route via PUT must keep is_demo=1 and NOT switch mode out of demo
        demo_routes = client.get("/api/routes").json()
        assert len(demo_routes) == 1
        dr = demo_routes[0]
        r_put = client.put(
            f"/api/routes/{dr['id']}",
            json={
                "name": "Demo Route Edited",
                "description": "tweaked",
                "activity_profile": dr["activity_profile"],
                "anchors": dr["anchors"],
                "segments": dr["segments"],
                "coordinates": dr["coordinates"],
                "distance_m": dr["distance_m"],
                "elevation_gain_m": dr["elevation_gain_m"],
                "elevation_loss_m": dr["elevation_loss_m"],
                "estimated_duration_sec": dr["estimated_duration_sec"],
            },
        )
        assert r_put.status_code == 200
        assert client.get("/api/settings/status").json()["data_mode"] == "demo"
        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT is_demo FROM planned_routes WHERE id = ?", (dr["id"],)).fetchone()
        assert row["is_demo"] == 1

        # 2) First personal write on fresh install (no user toggle yet) auto-switches to personal
        r_up1 = client.post("/api/activities/upload", files={"file": ("first.gpx", gpx, "application/gpx+xml")})
        assert r_up1.status_code == 200
        assert client.get("/api/settings/status").json()["data_mode"] == "personal"

        # 3) Once user explicitly chooses demo via PUT /api/settings/data-mode, subsequent writes keep demo mode
        r_toggle = client.put("/api/settings/data-mode", json={"mode": "demo"})
        assert r_toggle.status_code == 200
        assert client.get("/api/settings/status").json()["data_mode"] == "demo"

        r_up2 = client.post("/api/activities/upload", files={"file": ("second.gpx", gpx, "application/gpx+xml")})
        assert r_up2.status_code == 200
        assert client.get("/api/settings/status").json()["data_mode"] == "demo"
        assert not any(
            isinstance(w, dict) and w.get("code") == "AUTO_SWITCHED_TO_PERSONAL_MODE"
            for w in r_up2.json().get("warnings", [])
        )


def test_b3_zero_elevation_vs_missing_elevation_and_overview_totals(make_app_client):
    client, db_mod = make_app_client()
    flat_gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Flat Track</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100.0</ele><time>2026-10-01T08:00:00Z</time></trkpt>
  <trkpt lat="60.105" lon="10.105"><ele>100.0</ele><time>2026-10-01T08:05:00Z</time></trkpt>
</trkseg></trk></gpx>"""
    no_ele_gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>No Ele Track</name><trkseg>
  <trkpt lat="60.2" lon="10.2"><time>2026-10-02T08:00:00Z</time></trkpt>
  <trkpt lat="60.205" lon="10.205"><time>2026-10-02T08:05:00Z</time></trkpt>
</trkseg></trk></gpx>"""

    with client:
        # 1) Direct upsert without elevation stores NULL (not 0.0)
        with db_mod.get_conn() as conn:
            no_ele_id = db_mod.upsert_activity(
                conn,
                external_id="oura_no_ele",
                source="oura",
                device_name="Oura Ring",
                device_type="ring",
                name="Oura Walk",
                activity_type="walking",
                start_time="2026-10-03T08:00:00+00:00",
                duration_sec=1200.0,
                distance_m=2000.0,
            )
            row = conn.execute(
                "SELECT elevation_gain_m, elevation_loss_m FROM activities WHERE id = ?", (no_ele_id,)
            ).fetchone()
        assert row["elevation_gain_m"] is None
        assert row["elevation_loss_m"] is None

        # 2) Flat GPX with <ele>100.0</ele> stores 0.0; GPX without <ele> stores NULL
        r_flat = client.post("/api/activities/upload", files={"file": ("flat.gpx", flat_gpx, "application/gpx+xml")})
        r_noele = client.post("/api/activities/upload", files={"file": ("noele.gpx", no_ele_gpx, "application/gpx+xml")})
        assert r_flat.status_code == 200 and r_noele.status_code == 200

        d_flat = client.get(f"/api/activities/{r_flat.json()['id']}").json()
        d_noele = client.get(f"/api/activities/{r_noele.json()['id']}").json()
        assert d_flat["elevation_gain_m"] == 0.0
        assert d_noele["elevation_gain_m"] is None

        # 3) Overview totals handle mix of NULL and numeric values without error
        ov = client.get("/api/health/overview?days=365").json()
        assert ov["activity_totals"]["count"] == 3
        assert ov["activity_totals"]["total_gain_m"] == 0.0
        assert ov["activity_totals"]["total_distance_m"] > 2000.0


def test_b4_overlap_detection_never_mixes_demo_and_personal_activities(make_app_client):
    client, db_mod = make_app_client()
    with client:
        from app.services.priority import detect_and_resolve_overlaps

        with db_mod.get_conn() as conn:
            demo_id = db_mod.upsert_activity(
                conn,
                external_id="demo_overlap_1",
                source="demo",
                device_name="Demo Watch",
                device_type="watch",
                name="Demo Run",
                activity_type="running",
                start_time="2026-10-05T09:00:00+00:00",
                duration_sec=1800.0,
                has_gps=True,
            )
            pers_id = db_mod.upsert_activity(
                conn,
                external_id="pers_overlap_1",
                source="garmin_api",
                device_name="Fenix",
                device_type="watch",
                name="Real Run",
                activity_type="running",
                start_time="2026-10-05T09:00:30+00:00",
                duration_sec=1800.0,
                has_gps=True,
            )
            groups = detect_and_resolve_overlaps(conn)
            rows = {
                r["id"]: dict(r)
                for r in conn.execute(
                    "SELECT id, overlap_group_id, is_duplicate_hidden FROM activities WHERE id IN (?, ?)",
                    (demo_id, pers_id),
                ).fetchall()
            }

        assert groups == 0
        assert rows[demo_id]["overlap_group_id"] is None
        assert rows[pers_id]["overlap_group_id"] is None
        assert rows[demo_id]["is_duplicate_hidden"] == 0
        assert rows[pers_id]["is_duplicate_hidden"] == 0
