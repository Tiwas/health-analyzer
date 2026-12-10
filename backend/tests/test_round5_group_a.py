from __future__ import annotations

import io
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch


def _make_kmz_with_n_kmls(count: int) -> bytes:
    buf = io.BytesIO()
    kml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
        '<Placemark><name>T</name><LineString><coordinates>'
        '10.75,59.91,100 10.76,59.92,110'
        '</coordinates></LineString></Placemark>'
        '</Document></kml>'
    )
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(count):
            zf.writestr(f"track_{i}.kml", kml_body)
    return buf.getvalue()


def test_a2_kmz_rejects_too_many_kml_files_and_allows_small_count(make_app_client):
    client, _ = make_app_client()
    with client:
        kmz_51 = _make_kmz_with_n_kmls(51)
        r_bad = client.post(
            "/api/activities/upload",
            files={"file": ("many.kmz", kmz_51, "application/vnd.google-earth.kmz")},
        )
        assert r_bad.status_code == 400
        detail = r_bad.json()["detail"]
        assert detail["code"] == "KMZ_TOO_MANY_FILES"
        assert detail["params"]["max_files"] == 50

        kmz_2 = _make_kmz_with_n_kmls(2)
        r_ok = client.post(
            "/api/activities/upload",
            files={"file": ("two.kmz", kmz_2, "application/vnd.google-earth.kmz")},
        )
        assert r_ok.status_code == 200

    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    assert "KMZ_TOO_MANY_FILES:" in en_text
    assert "KMZ_TOO_MANY_FILES:" in nb_text


def test_a3_oauth_error_requires_matching_state_and_enforces_ttl(make_app_client):
    client, db_mod = make_app_client()
    import app.services.providers as prov_mod

    with client:
        client.post(
            "/api/providers/strava/credentials",
            json={"client_id": "cid", "client_secret": "csec"},
        )

        # 1) Start OAuth at fixed timestamp t=1000
        with patch.object(prov_mod.time, "time", return_value=1000.0):
            r_auth = client.post("/api/providers/strava/authorize?frontend_origin=http://localhost:5173")
        assert r_auth.status_code == 200
        auth_url = r_auth.json()["authorize_url"]
        real_state = parse_qs(urlparse(auth_url).query)["state"][0]
        with db_mod.get_conn() as conn:
            before_val = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'oauth_state_strava'"
            ).fetchone()["value"]

        # 2) Callback with error and WRONG state must NOT modify stored state and returns 400 fixed HTML
        with patch.object(prov_mod.time, "time", return_value=1010.0):
            r_spoof = client.get(
                "/api/providers/strava/callback?error=access_denied&state=wrong-state",
                follow_redirects=False,
            )
        assert r_spoof.status_code == 400
        assert "Could not complete sign-in for strava." in r_spoof.text
        assert "access_denied" not in r_spoof.text
        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_strava'").fetchone()
            assert row is not None and row["value"] == before_val, "Spoofed error callback modified stored OAuth state!"

        # 3) Callback with error and MATCHING state deletes stored state and redirects with 307
        with patch.object(prov_mod.time, "time", return_value=1020.0):
            r_ok = client.get(
                f"/api/providers/strava/callback?error=access_denied&state={real_state}",
                follow_redirects=False,
            )
        assert r_ok.status_code == 307
        assert r_ok.headers["location"] == "http://localhost:5173/?oauth_error=OAUTH_PROVIDER_ERROR&provider=strava"
        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_strava'").fetchone()
            assert row is None

        # 4) State older than OAUTH_STATE_TTL_S (600s) is treated as OAUTH_STATE_MISSING
        import asyncio
        import pytest
        from app.errors import DomainError

        with patch.object(prov_mod.time, "time", return_value=2000.0):
            r_auth2 = client.post("/api/providers/strava/authorize?frontend_origin=http://localhost:5173")
        real_state2 = parse_qs(urlparse(r_auth2.json()["authorize_url"]).query)["state"][0]

        with patch.object(prov_mod.time, "time", return_value=2601.0):
            with pytest.raises(DomainError) as exc_exp:
                asyncio.run(prov_mod.exchange_oauth_code("strava", code="somecode", state=real_state2))
            assert exc_exp.value.code == "OAUTH_STATE_MISSING"
        with db_mod.get_conn() as conn:
            assert conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_strava'").fetchone() is None
