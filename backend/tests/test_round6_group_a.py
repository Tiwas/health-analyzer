from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest


def test_a1_privacy_validation_and_corrupt_stored_values_fallback(make_app_client):
    client, db_mod = make_app_client()
    with client:
        # 1) Invalid inputs must return HTTP 422
        invalid_payloads = [
            '{"enabled": true, "radius_m": -1}',
            '{"enabled": true, "radius_m": 0}',
            '{"enabled": true, "radius_m": NaN}',
            '{"enabled": true, "radius_m": 10001}',
            '{"enabled": true, "home_lat": 999, "home_lon": 10.0, "radius_m": 300}',
            '{"enabled": true, "home_lat": 60.0, "home_lon": -181, "radius_m": 300}',
            '{"enabled": true, "home_lat": 60.0, "radius_m": 300}',
            '{"enabled": true, "home_lon": 10.0, "radius_m": 300}',
        ]
        for raw_json in invalid_payloads:
            r = client.post(
                "/api/settings/privacy",
                content=raw_json,
                headers={"Content-Type": "application/json"},
            )
            assert r.status_code == 422, f"Expected 422 for {raw_json}, got {r.status_code}: {r.text}"

        # 2) Valid values still succeed
        r_ok = client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 59.91, "home_lon": 10.75, "radius_m": 350.0},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["home_lat"] == 59.91
        assert r_ok.json()["radius_m"] == 350.0

        # 3) Corrupt stored values in app_settings must fall back to safe masking (default radius, None home -> start/end)
        fixed_salt = "a1" * 32
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
                (fixed_salt,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_settings', ?)",
                (json.dumps({"enabled": True, "home_lat": 999.0, "home_lon": 10.0, "radius_m": -50.0}),),
            )

        gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Corrupt Zone Run</name><trkseg>
  <trkpt lat="60.0000" lon="10.0000"><ele>100</ele><time>2026-10-01T08:00:00Z</time></trkpt>
  <trkpt lat="60.0005" lon="10.0000"><ele>102</ele><time>2026-10-01T08:01:00Z</time></trkpt>
  <trkpt lat="60.0150" lon="10.0000"><ele>120</ele><time>2026-10-01T08:15:00Z</time></trkpt>
  <trkpt lat="60.0300" lon="10.0000"><ele>130</ele><time>2026-10-01T08:30:00Z</time></trkpt>
</trkseg></trk></gpx>"""
        r_up = client.post(
            "/api/activities/upload",
            files={"file": ("corrupt_zone.gpx", gpx, "application/gpx+xml")},
        )
        assert r_up.status_code == 200
        act_id = r_up.json()["id"]

        r_det = client.get(f"/api/activities/{act_id}")
        assert r_det.status_code == 200
        pts = r_det.json()["tracks"][0]["points"]
        # Start (60.0000) and end (60.0300) must be masked; middle point (60.0150) remains visible
        assert len(pts) == 1
        assert pts[0]["lat"] == pytest.approx(60.015, abs=1e-4)

        # 4) Previously stored radius > 10,000 m must NOT be downgraded to 300 m (preserve existing protection)
        from app.services.privacy import load_privacy_settings

        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_settings', ?)",
                (json.dumps({"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 15000.0}),),
            )
            loaded = load_privacy_settings(conn)
        assert loaded["radius_m"] == 15000.0


def test_a2_oauth_state_preserved_on_wrong_code_non_ascii_safe_and_authorize_is_post(make_app_client):
    client, db_mod = make_app_client()
    import app.services.providers as prov_mod

    with client:
        client.post(
            "/api/providers/oura/credentials",
            json={"client_id": "cid", "client_secret": "csec"},
        )

        # 1) GET /authorize must return 405; POST /authorize from disallowed Origin must return 403
        r_get = client.get("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r_get.status_code == 405

        r_evil = client.post(
            "/api/providers/oura/authorize?frontend_origin=http://localhost:5173",
            headers={"Origin": "https://evil.example"},
        )
        assert r_evil.status_code == 403

        # 2) Valid POST /authorize stores state
        with patch.object(prov_mod.time, "time", return_value=5000.0):
            r_auth = client.post("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r_auth.status_code == 200
        real_state = parse_qs(urlparse(r_auth.json()["authorize_url"]).query)["state"][0]

        with db_mod.get_conn() as conn:
            before_val = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'oauth_state_oura'"
            ).fetchone()["value"]

        # 3) Callback with code and WRONG state redirects with OAUTH_STATE_INVALID and keeps stored row byte-identical
        with patch.object(prov_mod.time, "time", return_value=5010.0):
            r_wrong = client.get(
                "/api/providers/oura/callback?code=evil&state=wrong-state",
                follow_redirects=False,
            )
        assert r_wrong.status_code == 307
        assert r_wrong.headers["location"] == "http://localhost:5173/?oauth_error=OAUTH_STATE_INVALID&provider=oura"

        with db_mod.get_conn() as conn:
            after_val = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'oauth_state_oura'"
            ).fetchone()["value"]
        assert after_val == before_val

        # 4) Non-ASCII state (ø) across all three callback branches never causes HTTP 500
        with patch.object(prov_mod.time, "time", return_value=5020.0):
            r_u1 = client.get("/api/providers/oura/callback?error=access_denied&state=%C3%B8", follow_redirects=False)
            r_u2 = client.get("/api/providers/oura/callback?state=%C3%B8", follow_redirects=False)
            r_u3 = client.get("/api/providers/oura/callback?code=abc&state=%C3%B8", follow_redirects=False)
        assert r_u1.status_code == 400
        assert r_u2.status_code == 400
        assert r_u3.status_code == 307

        # Stored state is STILL byte-identical after all spoofed/non-ASCII callbacks
        with db_mod.get_conn() as conn:
            after_u_val = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'oauth_state_oura'"
            ).fetchone()["value"]
        assert after_u_val == before_val

        # 5) Genuine callback with matching state succeeds and consumes the state
        def token_ok(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"access_token": "real_tok", "refresh_token": "real_ref", "expires_in": 3600})

        orig_async_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(token_ok)
            return orig_async_client(*args, **kwargs)

        with (
            patch.object(prov_mod.time, "time", return_value=5030.0),
            patch("app.services.providers.httpx.AsyncClient", side_effect=fake_client),
        ):
            r_good = client.get(
                f"/api/providers/oura/callback?code=goodcode&state={real_state}",
                follow_redirects=False,
            )
        assert r_good.status_code == 307
        assert r_good.headers["location"] == "http://localhost:5173/?oauth_connected=oura"
        with db_mod.get_conn() as conn:
            assert conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_oura'").fetchone() is None


def test_a3_zip_entry_count_rejected_before_zipfile_opens(make_app_client):
    client, _ = make_app_client()
    # Craft raw bytes with 1001 central directory header signatures (starts with PK so _unpack_fit_if_zip enters zip branch)
    fake_zip_1001 = b"PK\x03\x04" + (b"PK\x01\x02" * 1001)

    with client:
        with patch("app.services.parsers.zipfile.ZipFile", side_effect=AssertionError("ZipFile must not be called!")):
            r_kmz = client.post(
                "/api/activities/upload",
                files={"file": ("flood.kmz", fake_zip_1001, "application/vnd.google-earth.kmz")},
            )
            assert r_kmz.status_code == 400
            d_kmz = r_kmz.json()["detail"]
            assert d_kmz["code"] == "ZIP_TOO_MANY_ENTRIES"
            assert d_kmz["params"]["max_entries"] == 1000

            r_fit = client.post(
                "/api/activities/upload",
                files={"file": ("flood.fit", fake_zip_1001, "application/octet-stream")},
            )
            assert r_fit.status_code == 400
            d_fit = r_fit.json()["detail"]
            assert d_fit["code"] == "ZIP_TOO_MANY_ENTRIES"
            assert d_fit["params"]["max_entries"] == 1000

    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    assert "ZIP_TOO_MANY_ENTRIES:" in en_text
    assert "ZIP_TOO_MANY_ENTRIES:" in nb_text


def test_a4_empty_privacy_salt_row_is_replaced_and_stable(make_app_client):
    from app.services.privacy import get_or_create_privacy_salt

    client, db_mod = make_app_client()
    locked_salt = "a4" * 32
    with client:
        with patch("app.services.privacy.secrets.token_hex", return_value=locked_salt):
            with db_mod.get_conn() as conn:
                conn.execute("INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', '')")
                s1 = get_or_create_privacy_salt(conn)
                s2 = get_or_create_privacy_salt(conn)
        assert s1 == locked_salt
        assert s1 == s2
