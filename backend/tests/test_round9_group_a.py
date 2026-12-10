from __future__ import annotations

import json

import pytest

from app.services.geo import haversine_m

HOME_LAT = 60.0
HOME_LON = 10.0
RADIUS_M = 300.0
LOCKED_SALT = "round9-fixed-privacy-salt-0123456789abcdef"


def _build_route_coords_starting_at_home() -> list[list[float]]:
    """Return 20 points along a northward path starting at HOME_LAT/HOME_LON (~111 m per step, ~2.1 km total)."""
    coords: list[list[float]] = []
    for i in range(20):
        lat = round(HOME_LAT + i * 0.001, 6)
        lon = HOME_LON
        ele = round(120.0 + i * 3.5, 1)
        coords.append([lon, lat, ele])
    return coords


def _create_personal_route(client, name: str = "Home Start Route", coords: list[list[float]] | None = None) -> int:
    pts = coords or _build_route_coords_starting_at_home()
    payload = {
        "name": name,
        "description": "Starts inside privacy zone",
        "activity_profile": "trail",
        "anchors": [
            {"id": "a1", "lat": pts[0][1], "lon": pts[0][0], "label": "Start"},
            {"id": "a2", "lat": pts[-1][1], "lon": pts[-1][0], "label": "End"},
        ],
        "segments": [],
        "coordinates": pts,
        "distance_m": 2100.0,
        "elevation_gain_m": 66.5,
        "elevation_loss_m": 0.0,
        "estimated_duration_sec": 1500,
    }
    res = client.post("/api/routes", json=payload)
    assert res.status_code == 200, res.text
    return int(res.json()["id"])


def _set_privacy(client, db_mod, *, enabled: bool) -> None:
    with db_mod.get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
            (LOCKED_SALT,),
        )
    res = client.post(
        "/api/settings/privacy",
        json={
            "enabled": enabled,
            "home_lat": HOME_LAT,
            "home_lon": HOME_LON,
            "radius_m": RADIUS_M,
        },
    )
    assert res.status_code == 200, res.text


def test_a1_planned_route_track_masked_when_privacy_enabled(make_app_client):
    client, db_mod = make_app_client(seed_demo=False)
    with client:
        raw_coords = _build_route_coords_starting_at_home()
        route_id = _create_personal_route(client, coords=raw_coords)
        _set_privacy(client, db_mod, enabled=True)

        # GET /api/routes must still return unmasked coordinates for the route planner
        list_res = client.get("/api/routes")
        assert list_res.status_code == 200
        listed = next(r for r in list_res.json() if r["id"] == route_id)
        assert listed["coordinates"] == raw_coords

        # GET /api/routes/{id}/track must mask points inside the configured radius around home
        track_res = client.get(f"/api/routes/{route_id}/track")
        assert track_res.status_code == 200, track_res.text
        body = track_res.json()
        assert body["id"] == route_id
        assert body["name"] == "Home Start Route"
        masked_coords = body["coordinates"]
        assert 0 < len(masked_coords) < len(raw_coords)
        for coord in masked_coords:
            assert len(coord) == 3  # preserves [lon, lat, ele]
            dist = haversine_m(HOME_LAT, HOME_LON, coord[1], coord[0])
            assert dist >= RADIUS_M
        # Surviving points keep exact original coordinates (no re-encoding drift)
        assert all(c in raw_coords for c in masked_coords)


def test_a1_planned_route_track_preserves_2d_coords(make_app_client):
    client, db_mod = make_app_client(seed_demo=False)
    with client:
        coords_2d = [[HOME_LON, round(HOME_LAT + i * 0.001, 6)] for i in range(15)]
        route_id = _create_personal_route(client, name="2D Route", coords=coords_2d)
        _set_privacy(client, db_mod, enabled=True)

        res = client.get(f"/api/routes/{route_id}/track")
        assert res.status_code == 200, res.text
        masked = res.json()["coordinates"]
        assert 0 < len(masked) < len(coords_2d)
        assert all(len(c) == 2 for c in masked)
        assert all(haversine_m(HOME_LAT, HOME_LON, c[1], c[0]) >= RADIUS_M for c in masked)


def test_a1_planned_route_track_apply_privacy_false_returns_all_points(make_app_client):
    client, db_mod = make_app_client(seed_demo=False)
    with client:
        raw_coords = _build_route_coords_starting_at_home()
        route_id = _create_personal_route(client, coords=raw_coords)
        _set_privacy(client, db_mod, enabled=True)

        res = client.get(f"/api/routes/{route_id}/track?apply_privacy=false")
        assert res.status_code == 200, res.text
        assert res.json()["coordinates"] == raw_coords


def test_a1_planned_route_track_returns_all_points_when_privacy_disabled(make_app_client):
    client, db_mod = make_app_client(seed_demo=False)
    with client:
        raw_coords = _build_route_coords_starting_at_home()
        route_id = _create_personal_route(client, coords=raw_coords)
        _set_privacy(client, db_mod, enabled=False)

        res = client.get(f"/api/routes/{route_id}/track")
        assert res.status_code == 200, res.text
        assert res.json()["coordinates"] == raw_coords


def test_a1_planned_route_track_unknown_id_and_other_mode_return_404(make_app_client):
    client, db_mod = make_app_client(seed_demo=True)
    with client:
        # Unknown ID
        res_unknown = client.get("/api/routes/999999/track")
        assert res_unknown.status_code == 404
        assert res_unknown.json()["detail"]["code"] == "ROUTE_NOT_FOUND"

        # Capture a demo route ID while in demo mode
        demo_routes = client.get("/api/routes").json()
        assert len(demo_routes) >= 1
        demo_route_id = demo_routes[0]["id"]

        # Create a personal route (auto-switches data mode to personal)
        personal_route_id = _create_personal_route(client, name="Personal Only")

        # In personal mode, demo route must 404 with ROUTE_NOT_FOUND
        res_demo_in_personal = client.get(f"/api/routes/{demo_route_id}/track")
        assert res_demo_in_personal.status_code == 404
        assert res_demo_in_personal.json()["detail"]["code"] == "ROUTE_NOT_FOUND"

        # Switch back to demo mode; personal route must 404 with ROUTE_NOT_FOUND
        assert client.put("/api/settings/data-mode", json={"mode": "demo"}).status_code == 200
        res_personal_in_demo = client.get(f"/api/routes/{personal_route_id}/track")
        assert res_personal_in_demo.status_code == 404
        assert res_personal_in_demo.json()["detail"]["code"] == "ROUTE_NOT_FOUND"


def test_a1_planned_route_track_fails_closed_when_salt_missing(make_app_client, monkeypatch):
    import app.routers.routes as routes_mod

    client, db_mod = make_app_client(seed_demo=False)
    with client:
        raw_coords = _build_route_coords_starting_at_home()
        route_id = _create_personal_route(client, coords=raw_coords)
        _set_privacy(client, db_mod, enabled=True)

        # Simulate missing privacy salt when privacy masking is enabled
        monkeypatch.setattr(
            routes_mod,
            "load_privacy_context",
            lambda conn=None: (
                {"enabled": True, "home_lat": HOME_LAT, "home_lon": HOME_LON, "radius_m": RADIUS_M},
                None,
            ),
        )

        # Must fail closed — never return raw coordinates
        from fastapi.testclient import TestClient

        no_raise_client = TestClient(client.app, base_url="http://localhost", raise_server_exceptions=False)
        res = no_raise_client.get(f"/api/routes/{route_id}/track")
        assert res.status_code == 500
        assert "coordinates" not in res.text
        assert str(HOME_LAT) not in res.text


def test_a1_shared_mask_track_payload_lives_in_privacy_service():
    from app.services.privacy import mask_track_payload

    pts = [{"lat": HOME_LAT + i * 0.001, "lon": HOME_LON, "dist_m": i * 111.0} for i in range(12)]
    cfg = {"enabled": True, "home_lat": HOME_LAT, "home_lon": HOME_LON, "radius_m": RADIUS_M}

    masked_pts, masked_snapped, masked_wpts = mask_track_payload(
        pts,
        None,
        [],
        cfg,
        True,
        seed_id="planned_route:42",
        privacy_salt=LOCKED_SALT,
    )
    assert masked_snapped is None
    assert masked_wpts == []
    assert 0 < len(masked_pts) < len(pts)
    assert all(haversine_m(HOME_LAT, HOME_LON, p["lat"], p["lon"]) >= RADIUS_M for p in masked_pts)

    with pytest.raises(ValueError):
        mask_track_payload(pts, None, [], cfg, True, seed_id="planned_route:42", privacy_salt=None)
