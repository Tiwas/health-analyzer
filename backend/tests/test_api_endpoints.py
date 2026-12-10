import pytest


def test_overview_activities_and_route_planner_crud(make_app_client):
    client, _ = make_app_client(seed_demo=True)
    with client:
        assert client.get("/api/ping").status_code == 200

        ov = client.get("/api/health/overview")
        assert ov.status_code == 200
        ov_data = ov.json()
        assert len(ov_data["health_series"]) == 30
        assert len(ov_data["sleep_series"]) == 30
        assert len(ov_data["recent_activities"]) >= 4

        acts = client.get("/api/activities?device_type=alpha").json()
        assert len(acts) >= 1
        alpha_id = acts[0]["id"]

        detail = client.get(f"/api/activities/{alpha_id}").json()
        assert len(detail["tracks"]) == 3  # handler + 2 dogs

        seg = client.post(
            f"/api/activities/{alpha_id}/segment-stats",
            json={"track_index": 0, "start_idx": 0, "end_idx": 10, "use_snapped": False},
        )
        assert seg.status_code == 200
        assert seg.json()["distance_m"] > 0

        # Geocode endpoint supports coordinates directly without external network calls
        geo_resp = client.get("/api/routes/geocode?q=61.4910, 8.8130")
        assert geo_resp.status_code == 200
        geo_items = geo_resp.json()
        assert len(geo_items) == 1
        assert abs(geo_items[0]["lat"] - 61.4910) < 1e-4
        assert abs(geo_items[0]["lon"] - 8.8130) < 1e-4

        # Planned route create + export GPX
        created = client.post(
            "/api/routes",
            json={
                "name": "Testtur Nordmarka",
                "description": "Test",
                "activity_profile": "trail",
                "anchors": [
                    {"id": "a1", "lat": 60.0, "lon": 10.7, "label": "Start"},
                    {"id": "a2", "lat": 60.01, "lon": 10.71, "label": "Slutt"},
                ],
                "segments": [
                    {
                        "id": "s1",
                        "from_anchor_id": "a1",
                        "to_anchor_id": "a2",
                        "mode": "freehand",
                        "control_point": None,
                        "coordinates": [[10.7, 60.0], [10.71, 60.01]],
                        "distance_m": 1240,
                        "snapped": False,
                    }
                ],
                "coordinates": [[10.7, 60.0], [10.71, 60.01]],
                "distance_m": 1240,
                "elevation_gain_m": 50,
                "elevation_loss_m": 20,
                "estimated_duration_sec": 1100,
            },
        )
        assert created.status_code == 200
        rid = created.json()["id"]

        gpx_resp = client.get(f"/api/routes/{rid}/export.gpx")
        assert gpx_resp.status_code == 200
        assert "<gpx" in gpx_resp.text
        assert "Testtur Nordmarka" in gpx_resp.text

        # Saving an API key clears synthetic demo data by default while keeping user routes
        status_before = client.get("/api/settings/status").json()
        assert status_before["has_demo_data"] is True

        save_res = client.post("/api/settings/api-key", json={"api_key": "GCDC_FAKE_KEY", "clear_demo": True})
        assert save_res.status_code == 200
        assert save_res.json()["demo_cleared"]["activities_removed"] >= 4

        status_after = client.get("/api/settings/status").json()
        assert status_after["has_demo_data"] is False
        assert status_after["data_mode"] == "personal"
        assert len(client.get("/api/activities").json()) == 0
        # User's own planned route is preserved
        assert any(r["name"] == "Testtur Nordmarka" for r in client.get("/api/routes").json())

        # OAuth2 redirect_uri normalizes 127.0.0.1 -> localhost (required by Oura)
        prov_list = client.get("/api/providers", headers={"host": "127.0.0.1:8000"}).json()
        oura = next(p for p in prov_list if p["provider"] == "oura")
        assert oura["redirect_uri"].startswith("http://localhost:8000/")


@pytest.mark.parametrize(
    ("url", "raw", "expected"),
    [
        # error branch: attacker-controlled ?error= is not reflected at all (fixed HTML message)
        (
            "/api/providers/oura/callback?error=%3Cscript%3Ealert(1)%3C%2Fscript%3E",
            "<script>alert(1)</script>",
            "Could not complete sign-in for oura.",
        ),
        # missing-code branch: attacker-controlled provider path segment is escaped
        (
            "/api/providers/%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E/callback",
            "<img src=x onerror=alert(1)>",
            "&lt;img src=x onerror=alert(1)&gt;",
        ),
        # exchange-failure branch: unknown provider is escaped
        (
            "/api/providers/%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E/callback?code=abc",
            "<img src=x onerror=alert(1)>",
            "&lt;img src=x onerror=alert(1)&gt;",
        ),
    ],
)
def test_oauth_callback_escapes_reflected_input(make_app_client, url: str, raw: str, expected: str):
    client, _ = make_app_client(seed_demo=True)
    with client:
        resp = client.get(url)
        assert resp.status_code == 400
        assert raw not in resp.text
        assert expected in resp.text
