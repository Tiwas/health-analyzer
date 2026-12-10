from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


@pytest.mark.anyio
async def test_b1_raw_exception_text_hidden_in_garmin_sync_and_valhalla_snapping(make_app_client):
    from app.services.routing import snap_gps_track_valhalla

    client, _ = make_app_client()
    with client:
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})

        def connect_boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("hemmelig-url?token=x")

        orig_async_client = httpx.AsyncClient

        def fake_async_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(connect_boom)
            return orig_async_client(*args, **kwargs)

        with (
            patch.dict("sys.modules", {"garmin_personal_api": None}),
            patch("app.services.garmin_api.httpx.AsyncClient", side_effect=fake_async_client),
        ):
            r = client.post("/api/settings/sync", json={"days_back": 7, "include_fit_files": False})

        assert r.status_code == 502
        detail = r.json()["detail"]
        assert detail["code"] == "GARMIN_SYNC_FAILED"
        assert detail["params"]["reason"] == "ConnectError"
        assert "hemmelig" not in json.dumps(detail)

        # Valhalla snapping hides raw exception text and exposes only exception class name
        pts = [
            {"lat": 60.0, "lon": 10.0, "ele_raw": 100.0},
            {"lat": 60.01, "lon": 10.01, "ele_raw": 110.0},
        ]
        with patch("app.services.routing.httpx.AsyncClient", side_effect=fake_async_client):
            _, ok, msg = await snap_gps_track_valhalla(pts, mode="snap_trail")
        assert ok is False
        assert msg["code"] == "SNAP_UNAVAILABLE"
        assert msg["params"]["reason"] == "ConnectError"
        assert "hemmelig" not in json.dumps(msg)


def test_b2_token_refresh_without_access_token_or_status_omits_status_param(make_app_client):
    client, db_mod = make_app_client()
    with client:
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token, refresh_token, expires_at)
                VALUES ('oura', 'oauth2', 'cid', 'csec', 'tok', 'rtok', ?)
                """,
                ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),),
            )

        def missing_token_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"error": "invalid_grant"})

        orig_async_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(missing_token_handler)
            return orig_async_client(*args, **kwargs)

        with patch("app.services.providers.httpx.AsyncClient", side_effect=fake_client):
            r = client.post("/api/providers/oura/sync?days_back=7")

        assert r.status_code == 502
        detail = r.json()["detail"]
        assert detail["code"] == "OAUTH_TOKEN_REFRESH_FAILED"
        assert "status" not in detail.get("params", {})

    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    assert "(status {{status}})" not in en_text
    assert "(status {{status}})" not in nb_text


def test_b3_empty_salt_raises_value_error_in_privacy_helpers():
    from app.services.geo import (
        _hmac_unit_float,
        effective_privacy_radius,
        resolve_privacy_zone,
        shift_privacy_anchor,
    )

    with pytest.raises(ValueError):
        resolve_privacy_zone([(60.0, 10.0)], 300.0, seed_id="x", salt="")
    with pytest.raises(ValueError):
        shift_privacy_anchor(60.0, 10.0, 300.0, "")
    with pytest.raises(ValueError):
        _hmac_unit_float("", "label")
    with pytest.raises(ValueError):
        effective_privacy_radius(300.0, seed_id="x", salt="")


def test_b4_salt_never_leaks_across_api_and_snap_segment_excludes_effective_zone(make_app_client):
    client, db_mod = make_app_client()
    fixed_salt = "b4" * 32
    with client:
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
                (fixed_salt,),
            )

        # 1) POST /api/settings/privacy must not leak privacy_salt
        r_priv = client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 300.0},
        )
        assert r_priv.status_code == 200
        assert fixed_salt not in json.dumps(r_priv.json())
        assert "privacy_salt" not in json.dumps(r_priv.json())

        # Create a GPS activity with points both inside and outside privacy zone
        gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Salt Check Run</name><trkseg>
  <trkpt lat="60.0001" lon="10.0001"><ele>100</ele><time>2026-10-01T08:00:00Z</time></trkpt>
  <trkpt lat="60.02" lon="10.02"><ele>120</ele><time>2026-10-01T08:15:00Z</time></trkpt>
  <trkpt lat="60.03" lon="10.03"><ele>130</ele><time>2026-10-01T08:30:00Z</time></trkpt>
</trkseg></trk></gpx>"""
        r_up = client.post(
            "/api/activities/upload",
            files={"file": ("salt_check.gpx", gpx, "application/gpx+xml")},
        )
        assert r_up.status_code == 200
        act_id = r_up.json()["id"]

        # 2) GET /api/activities and GET /api/activities/{id} must not leak privacy_salt
        r_list = client.get("/api/activities")
        assert r_list.status_code == 200
        list_json = json.dumps(r_list.json())
        assert fixed_salt not in list_json
        assert "privacy_salt" not in list_json

        r_det = client.get(f"/api/activities/{act_id}")
        assert r_det.status_code == 200
        det_json = json.dumps(r_det.json())
        assert fixed_salt not in det_json
        assert "privacy_salt" not in det_json

        # 3) /api/routes/snap-segment must exclude points inside the effective (shifted/salted) zone
        sent_to_valhalla: list[tuple[float, float]] = []

        async def fake_valhalla(points, mode="trail"):
            sent_to_valhalla.extend(points)
            return [[lon, lat] for lon, lat in points], 100.0, True, {"code": "SEGMENT_SNAPPED", "message": "ok", "params": {"mode": mode}}

        # Points at 305 m from home (outside base r=300, inside effective zone >= r + 0.35*r = 405 m)
        dlat_305 = 305.0 / 111320.0
        dlon_305 = 305.0 / (111320.0 * 0.5)
        snap_points = [
            [10.0, round(60.0 + dlat_305, 7)],  # 305 m N -> inside effective zone
            [round(10.0 + dlon_305, 7), 60.0],  # 305 m E -> inside effective zone
            [10.03, 60.03],                     # far outside
            [10.04, 60.04],                     # far outside
        ]
        with patch("app.routers.routes.route_segment_valhalla", side_effect=fake_valhalla):
            r_snap = client.post(
                "/api/routes/snap-segment",
                json={"points": snap_points, "mode": "trail"},
            )
        assert r_snap.status_code == 200
        assert sent_to_valhalla == [(10.03, 60.03), (10.04, 60.04)]


def test_b5_readme_documents_fixed_limits_and_salted_shifted_privacy_zone():
    repo_root = Path(__file__).resolve().parents[2]
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "MAX_XML_DEPTH" in readme or "64" in readme
    assert "MAX_KMZ_KML_FILES" in readme or "50" in readme
    assert "salt" in readme.lower()
    assert "shift" in readme.lower()
