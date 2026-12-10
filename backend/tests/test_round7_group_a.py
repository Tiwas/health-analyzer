from __future__ import annotations

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest


@pytest.mark.parametrize(
    "corrupt_value",
    [
        '{"enabled": true, "home_lat": 59.9,',
        "",
        "null",
        "[]",
        '"x"',
    ],
)
def test_a1_corrupt_privacy_settings_row_fails_closed_with_default_radius(make_app_client, corrupt_value: str):
    from app.services.privacy import DEFAULT_PRIVACY_RADIUS_M, load_privacy_settings

    client, db_mod = make_app_client()
    fixed_salt = "7a" * 32
    with client:
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
                (fixed_salt,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_settings', ?)",
                (corrupt_value,),
            )
            cfg = load_privacy_settings(conn)

        assert cfg["enabled"] is True
        assert cfg["radius_m"] == DEFAULT_PRIVACY_RADIUS_M
        assert cfg["home_lat"] is None
        assert cfg["home_lon"] is None

        # Activity with track must mask start and end points when row is corrupt
        gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Corrupt Row Run</name><trkseg>
  <trkpt lat="60.0000" lon="10.0000"><ele>100</ele><time>2026-10-01T08:00:00Z</time></trkpt>
  <trkpt lat="60.0150" lon="10.0000"><ele>120</ele><time>2026-10-01T08:15:00Z</time></trkpt>
  <trkpt lat="60.0300" lon="10.0000"><ele>130</ele><time>2026-10-01T08:30:00Z</time></trkpt>
</trkseg></trk></gpx>"""
        r_up = client.post(
            "/api/activities/upload",
            files={"file": ("corrupt_row.gpx", gpx, "application/gpx+xml")},
        )
        assert r_up.status_code == 200
        act_id = r_up.json()["id"]

        r_det = client.get(f"/api/activities/{act_id}")
        assert r_det.status_code == 200
        pts = r_det.json()["tracks"][0]["points"]
        assert len(pts) == 1
        assert pts[0]["lat"] == pytest.approx(60.015, abs=1e-4)


def test_a1_missing_privacy_row_is_disabled_and_invalid_radius_with_valid_home_masks_home(make_app_client):
    from app.services.privacy import DEFAULT_PRIVACY_RADIUS_M, load_privacy_settings

    client, db_mod = make_app_client()
    fixed_salt = "7b" * 32
    with client:
        with db_mod.get_conn() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = 'privacy_settings'")
            cfg_missing = load_privacy_settings(conn)
        assert cfg_missing["enabled"] is False
        assert cfg_missing["radius_m"] == DEFAULT_PRIVACY_RADIUS_M

        # Invalid radius (-50) together with VALID home (60.0, 10.0) must mask around home with default 300 m radius
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
                (fixed_salt,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_settings', ?)",
                (json.dumps({"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": -50}),),
            )
            cfg_valid_home = load_privacy_settings(conn)
        assert cfg_valid_home["enabled"] is True
        assert cfg_valid_home["home_lat"] == 60.0
        assert cfg_valid_home["home_lon"] == 10.0
        assert cfg_valid_home["radius_m"] == DEFAULT_PRIVACY_RADIUS_M

        # Track passes right by home (60.0, 10.0) in the middle, while start (60.03) and end (60.04) are far from home
        gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Valid Home Run</name><trkseg>
  <trkpt lat="60.0300" lon="10.0000"><ele>100</ele><time>2026-10-01T08:00:00Z</time></trkpt>
  <trkpt lat="60.0001" lon="10.0001"><ele>110</ele><time>2026-10-01T08:15:00Z</time></trkpt>
  <trkpt lat="60.0400" lon="10.0000"><ele>120</ele><time>2026-10-01T08:30:00Z</time></trkpt>
</trkseg></trk></gpx>"""
        r_up = client.post(
            "/api/activities/upload",
            files={"file": ("valid_home.gpx", gpx, "application/gpx+xml")},
        )
        assert r_up.status_code == 200
        act_id = r_up.json()["id"]

        r_det = client.get(f"/api/activities/{act_id}")
        assert r_det.status_code == 200
        pts = r_det.json()["tracks"][0]["points"]
        # Home point (60.0001) masked; far start (60.03) and end (60.04) preserved!
        assert len(pts) == 2
        assert pts[0]["lat"] == pytest.approx(60.03, abs=1e-4)
        assert pts[1]["lat"] == pytest.approx(60.04, abs=1e-4)


def test_a3_concurrent_oauth_state_race_allows_only_one_consumer_and_preserves_newer_state(make_app_client):
    client, db_mod = make_app_client()
    import app.services.providers as prov_mod

    with client:
        client.post(
            "/api/providers/oura/credentials",
            json={"client_id": "cid", "client_secret": "csec"},
        )
        with patch.object(prov_mod.time, "time", return_value=8000.0):
            r_auth = client.post("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r_auth.status_code == 200
        state1 = parse_qs(urlparse(r_auth.json()["authorize_url"]).query)["state"][0]

        orig_get_conn = prov_mod.get_conn

        # 1) Simulate concurrent consumer deleting the row between SELECT and DELETE
        class _RacingConn:
            def __init__(self, real_ctx, on_before_delete):
                self._real_ctx = real_ctx
                self._real = None
                self._on_before_delete = on_before_delete

            def __enter__(self):
                self._real = self._real_ctx.__enter__()
                return self

            def __exit__(self, *args):
                return self._real_ctx.__exit__(*args)

            def execute(self, sql, params=()):
                if sql.strip().upper().startswith("DELETE FROM APP_SETTINGS"):
                    self._on_before_delete()
                return self._real.execute(sql, params)

        def delete_from_other_conn():
            with orig_get_conn() as other:
                other.execute("DELETE FROM app_settings WHERE key = 'oauth_state_oura'")

        with (
            patch.object(prov_mod.time, "time", return_value=8010.0),
            patch.object(prov_mod, "get_conn", side_effect=lambda: _RacingConn(orig_get_conn(), delete_from_other_conn)),
        ):
            status, data = prov_mod._take_oauth_state("oura", state1)
        assert status == "missing"
        assert data is None

        # 2) Simulate an expired state being replaced by a newer state between SELECT and DELETE:
        #    the stale cleanup must NOT delete the newer state!
        with patch.object(prov_mod.time, "time", return_value=9000.0):
            r_old = client.post("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        old_state = parse_qs(urlparse(r_old.json()["authorize_url"]).query)["state"][0]

        newer_payload = json.dumps(
            {"state": "brand_new_state", "redirect_uri": "http://localhost:8000/cb", "frontend": "http://localhost:5173", "created_at": 9700.0}
        )

        def replace_with_newer():
            with orig_get_conn() as other:
                other.execute(
                    "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('oauth_state_oura', ?)",
                    (newer_payload,),
                )

        with (
            patch.object(prov_mod.time, "time", return_value=9701.0),
            patch.object(prov_mod, "get_conn", side_effect=lambda: _RacingConn(orig_get_conn(), replace_with_newer)),
        ):
            st_exp, _ = prov_mod._take_oauth_state("oura", old_state)
        assert st_exp == "missing"

        with orig_get_conn() as check_conn:
            surviving = check_conn.execute(
                "SELECT value FROM app_settings WHERE key = 'oauth_state_oura'"
            ).fetchone()
        assert surviving is not None
        assert surviving["value"] == newer_payload
