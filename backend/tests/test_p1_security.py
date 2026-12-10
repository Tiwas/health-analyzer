import importlib
import io
import json
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


def _make_client(
    tmp_path: Path,
    *,
    allowed_hosts: str | None = None,
    max_upload_mb: int | None = None,
    max_unzipped_mb: int | None = None,
    base_url: str = "http://localhost",
) -> tuple[TestClient, object]:
    db_file = tmp_path / "test_p1.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")
    if allowed_hosts is None:
        os.environ.pop("ALLOWED_HOSTS", None)
    else:
        os.environ["ALLOWED_HOSTS"] = allowed_hosts

    if max_upload_mb is None:
        os.environ.pop("MAX_UPLOAD_MB", None)
    else:
        os.environ["MAX_UPLOAD_MB"] = str(max_upload_mb)

    if max_unzipped_mb is None:
        os.environ.pop("MAX_UNZIPPED_MB", None)
    else:
        os.environ["MAX_UNZIPPED_MB"] = str(max_unzipped_mb)

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url=base_url), db_mod


def test_trusted_host_and_csrf_origin_protection(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        # Production defaults must allow localhost and reject spoofed/evil hosts as well as testserver
        assert client.get("/api/ping", headers={"Host": "localhost:8000"}).status_code == 200
        assert client.get("/api/ping", headers={"Host": "evil.example"}).status_code == 400
        assert client.get("/api/ping", headers={"Host": "testserver"}).status_code == 400

        # Mutating calls with disallowed Origin must be rejected (403)
        r_evil = client.post(
            "/api/settings/api-key",
            json={"api_key": "GCDC_TEST", "clear_demo": False},
            headers={"Origin": "https://evil.example"},
        )
        assert r_evil.status_code == 403

        r_null = client.post(
            "/api/settings/api-key",
            json={"api_key": "GCDC_TEST", "clear_demo": False},
            headers={"Origin": "null"},
        )
        assert r_null.status_code == 403

        # Allowed localhost Origin and requests without Origin must succeed
        r_local = client.post(
            "/api/settings/api-key",
            json={"api_key": "GCDC_TEST", "clear_demo": False},
            headers={"Origin": "http://localhost:5173"},
        )
        assert r_local.status_code == 200

        r_no_origin = client.post(
            "/api/settings/api-key",
            json={"api_key": "GCDC_TEST2", "clear_demo": False},
        )
        assert r_no_origin.status_code == 200


def test_upload_and_kmz_zip_bomb_limits(tmp_path: Path):
    client, _ = _make_client(tmp_path, max_upload_mb=1, max_unzipped_mb=1)
    with client:
        oversized = b"<gpx>" + (b"x" * (1024 * 1024 + 512)) + b"</gpx>"
        r_big = client.post(
            "/api/activities/upload",
            files={"file": ("big.gpx", oversized, "application/gpx+xml")},
        )
        assert r_big.status_code == 413

        # Small compressed KMZ that expands beyond 1 MB limit
        buf = io.BytesIO()
        large_kml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
            + ("<name>" + ("A" * 1000) + "</name>") * 1200
            + "</Document></kml>"
        ).encode("utf-8")
        assert len(large_kml) > 1024 * 1024
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("doc.kml", large_kml)
        kmz_bytes = buf.getvalue()
        assert len(kmz_bytes) < 100_000  # small upload, huge unzipped payload

        r_bomb = client.post(
            "/api/activities/upload",
            files={"file": ("bomb.kmz", kmz_bytes, "application/vnd.google-earth.kmz")},
        )
        assert r_bomb.status_code == 400


def test_privacy_zone_masks_waypoints_defaults_true_and_skips_external_calls(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        # Home at (60.0000, 10.0000), radius 300 m
        r_priv = client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 300.0},
        )
        assert r_priv.status_code == 200

        # Upload a GPX with points + waypoints both inside (~11 m) and outside (~1.1 km) home zone
        gpx = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Test">
  <wpt lat="60.0001" lon="10.0001"><name>HomeDog</name><sym>dog</sym></wpt>
  <wpt lat="60.0100" lon="10.0100"><name>TrailSummit</name><sym>flag</sym></wpt>
  <trk><name>Handler</name><trkseg>
    <trkpt lat="60.0000" lon="10.0000"><ele>111.0</ele><time>2026-01-01T10:00:00Z</time></trkpt>
    <trkpt lat="60.0002" lon="10.0002"><ele>112.0</ele><time>2026-01-01T10:00:10Z</time></trkpt>
    <trkpt lat="60.0100" lon="10.0100"><ele>220.0</ele><time>2026-01-01T10:05:00Z</time></trkpt>
    <trkpt lat="60.0110" lon="10.0110"><ele>230.0</ele><time>2026-01-01T10:06:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        r_up = client.post(
            "/api/activities/upload",
            files={"file": ("privacy_test.gpx", gpx.encode("utf-8"), "application/gpx+xml")},
        )
        assert r_up.status_code == 200
        act_id = r_up.json()["id"]

        # Default GET without apply_privacy query param must apply privacy masking
        d_default = client.get(f"/api/activities/{act_id}")
        assert d_default.status_code == 200
        tr = d_default.json()["tracks"][0]
        assert len(tr["points"]) == 2
        assert all(p["lat"] >= 60.005 for p in tr["points"])
        wpt_names = [w["name"] for w in tr["waypoints"]]
        assert "HomeDog" not in wpt_names
        assert "TrailSummit" in wpt_names

        # Explicit opt-out apply_privacy=false returns everything
        d_unmasked = client.get(f"/api/activities/{act_id}?apply_privacy=false")
        assert d_unmasked.status_code == 200
        tr_full = d_unmasked.json()["tracks"][0]
        assert len(tr_full["points"]) == 4
        assert "HomeDog" in [w["name"] for w in tr_full["waypoints"]]

        # Correcting elevation & snapping must NOT send inside-zone coords to external APIs
        sent_elev_coords: list[tuple[float, float]] = []
        sent_snap_points: list[tuple[float, float]] = []

        async def fake_elev(coords):
            sent_elev_coords.extend(coords)
            return [500.0 for _ in coords]

        async def fake_snap(pts, mode="snap_trail"):
            sent_snap_points.extend((p["lon"], p["lat"]) for p in pts)
            return [dict(p) for p in pts], True, "snapped ok"

        with (
            patch("app.services.elevation.fetch_elevations_for_coords", side_effect=fake_elev),
            patch("app.routers.activities.snap_gps_track_valhalla", side_effect=fake_snap),
        ):
            r_corr = client.post(
                f"/api/activities/{act_id}/correct",
                json={"correct_elevation": True, "position_mode": "snap_trail"},
            )
            assert r_corr.status_code == 200

        # Ensure zero inside-zone coordinates (< 60.005) were sent externally
        assert len(sent_elev_coords) > 0
        assert all(lat >= 60.005 for (_lon, lat) in sent_elev_coords)
        assert len(sent_snap_points) > 0
        assert all(lat >= 60.005 for (_lon, lat) in sent_snap_points)

        # Ensure raw elevation was preserved inside the privacy zone
        raw_pts = client.get(f"/api/activities/{act_id}?apply_privacy=false").json()["tracks"][0]["points"]
        assert raw_pts[0]["ele_corrected"] == 111.0
        assert raw_pts[1]["ele_corrected"] == 112.0
        assert raw_pts[2]["ele_corrected"] == 500.0


def test_oauth_state_single_use_and_open_redirect_protection(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        client.post(
            "/api/providers/oura/credentials",
            json={"client_id": "cid", "client_secret": "csec"},
        )

        # Reject disallowed frontend_origin on authorize
        r_bad_origin = client.post("/api/providers/oura/authorize?frontend_origin=https://evil.example")
        assert r_bad_origin.status_code == 400

        # Reject callback when no state was stored in DB
        r_missing_state = client.get("/api/providers/oura/callback?code=abc&state=forged")
        assert r_missing_state.status_code == 400

        # Generate valid state
        r_auth = client.post("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r_auth.status_code == 200
        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_oura'").fetchone()
        state = json.loads(row["value"])["state"]

        # Mismatched state must fail (redirect to allowed origin with OAUTH_STATE_INVALID) WITHOUT deleting stored state
        r_wrong = client.get(
            "/api/providers/oura/callback?code=abc&state=wrongstate",
            follow_redirects=False,
        )
        assert r_wrong.status_code in (302, 307)
        assert "oauth_error=OAUTH_STATE_INVALID" in r_wrong.headers["location"]
        with db_mod.get_conn() as conn:
            row_after = conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_oura'").fetchone()
        assert row_after["value"] == row["value"]

        # Valid authorize -> valid callback redirects to allowed origin and deletes state (single-use)
        r_auth2 = client.post("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        assert r_auth2.status_code == 200
        with db_mod.get_conn() as conn:
            row2 = conn.execute("SELECT value FROM app_settings WHERE key = 'oauth_state_oura'").fetchone()
        state2 = json.loads(row2["value"])["state"]

        class _DummyResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"access_token": "tok123", "refresh_token": "ref123", "expires_in": 3600}

        async def _fake_post(self, url, data=None, **kwargs):
            return _DummyResp()

        with patch("app.services.providers.httpx.AsyncClient.post", new=_fake_post):
            r_ok = client.get(
                f"/api/providers/oura/callback?code=goodcode&state={state2}",
                follow_redirects=False,
            )
            assert r_ok.status_code in (302, 307)
            assert r_ok.headers["location"] == "http://localhost:5173/?oauth_connected=oura"

        r_replay_after_ok = client.get(
            f"/api/providers/oura/callback?code=goodcode&state={state2}",
            follow_redirects=False,
        )
        assert r_replay_after_ok.status_code == 400


def test_db_chmod_0600_on_posix(tmp_path: Path):
    import os as std_os
    import app.db as db_mod

    db_file = tmp_path / "secret.db"
    calls: list[tuple[str, int]] = []

    with (
        patch.object(std_os, "name", "posix"),
        patch.object(std_os, "chmod", side_effect=lambda p, m: calls.append((str(p), m))),
    ):
        db_mod.init_db(db_file)

    assert any(p == str(db_file) and mode == 0o600 for p, mode in calls)
