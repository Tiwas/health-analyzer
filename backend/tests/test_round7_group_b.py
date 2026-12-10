from __future__ import annotations

from unittest.mock import patch

from fastapi.testclient import TestClient


def test_b2_route_planner_fails_closed_when_salt_is_empty(make_app_client):
    client, _ = make_app_client()
    app = client.app

    valhalla_called = False

    async def fake_valhalla(points, mode="trail"):
        nonlocal valhalla_called
        valhalla_called = True
        return [[lon, lat] for lon, lat in points], 100.0, True, {"code": "SEGMENT_SNAPPED", "message": "ok", "params": {"mode": mode}}

    fake_ctx = (
        {"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 300.0},
        "",
    )

    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as c:
        with (
            patch("app.routers.routes.load_privacy_context", return_value=fake_ctx),
            patch("app.routers.routes.route_segment_valhalla", side_effect=fake_valhalla),
        ):
            r = c.post(
                "/api/routes/snap-segment",
                json={
                    "points": [[10.0, 60.0], [10.001, 60.001]],
                    "mode": "trail",
                },
            )
    assert r.status_code == 500
    assert valhalla_called is False
