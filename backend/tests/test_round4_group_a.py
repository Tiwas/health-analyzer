from __future__ import annotations

import json
import sqlite3
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


def test_a1_unclosed_xml_tags_rejected_with_low_memory(make_app_client):
    client, _ = make_app_client(max_upload_mb=10, max_xml_mb=10, max_xml_elements=50_000)
    # 5 MB of unclosed <a> tags (over 1.6M unclosed tags)
    payload = b"<a>" * (5 * 1024 * 1024 // 3)

    with client:
        tracemalloc.start()
        try:
            r = client.post(
                "/api/activities/upload",
                files={"file": ("unclosed.gpx", payload, "application/gpx+xml")},
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert r.status_code == 400
        code = r.json()["detail"]["code"]
        assert code in ("XML_TOO_DEEP", "XML_TOO_MANY_ELEMENTS")
        assert peak < 20 * 1024 * 1024, f"Peak memory too high: {peak / (1024 * 1024):.1f} MB"

    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    assert "XML_TOO_DEEP:" in en_text
    assert "XML_TOO_DEEP:" in nb_text


def test_a2_withings_api_and_refresh_errors_do_not_leak_payload_or_norwegian(make_app_client):
    client, db_mod = make_app_client()
    with client:
        # 1) Withings API error returns WITHINGS_API_ERROR without leaking secret detail or Norwegian text
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token, refresh_token, expires_at)
                VALUES ('withings', 'oauth2', 'cid', 'csec', 'tok', 'rtok', ?)
                """,
                ((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),),
            )

        def api_err_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": 401, "error": "hemmelig-detalj-api"})

        orig_async_client = httpx.AsyncClient

        def fake_api_err_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(api_err_handler)
            return orig_async_client(*args, **kwargs)

        with patch("app.services.providers.httpx.AsyncClient", side_effect=fake_api_err_client):
            r1 = client.post("/api/providers/withings/sync?days_back=7")

        assert r1.status_code == 502
        d1 = r1.json()["detail"]
        assert d1["code"] == "WITHINGS_API_ERROR"
        assert "status" not in d1.get("params", {})
        d1_json = json.dumps(d1)
        assert "hemmelig-detalj-api" not in d1_json
        assert "API-feil" not in d1_json

        # 2) Expired Withings token refresh error returns OAUTH_TOKEN_REFRESH_FAILED without leaking payload
        with db_mod.get_conn() as conn:
            conn.execute(
                "UPDATE provider_tokens SET expires_at = ? WHERE provider = 'withings'",
                ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),),
            )

        def refresh_err_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": 503, "error": "hemmelig-detalj-refresh"})

        def fake_refresh_err_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(refresh_err_handler)
            return orig_async_client(*args, **kwargs)

        with patch("app.services.providers.httpx.AsyncClient", side_effect=fake_refresh_err_client):
            r2 = client.post("/api/providers/withings/sync?days_back=7")

        assert r2.status_code == 502
        d2 = r2.json()["detail"]
        assert d2["code"] == "OAUTH_TOKEN_REFRESH_FAILED"
        assert "status" not in d2.get("params", {})
        assert "hemmelig-detalj-refresh" not in json.dumps(d2)

        # 3) Unexpected non-DomainError exception only exposes exception class name, not raw text
        def boom_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("secret-internal-host-10.0.0.5")

        def fake_boom_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(boom_handler)
            return orig_async_client(*args, **kwargs)

        with patch("app.services.providers.httpx.AsyncClient", side_effect=fake_boom_client):
            r3 = client.post("/api/providers/withings/sync?days_back=7")

        assert r3.status_code == 502
        d3 = r3.json()["detail"]
        assert d3["code"] == "PROVIDER_SYNC_FAILED"
        assert d3["params"]["reason"] == "ConnectError"
        assert "secret-internal-host-10.0.0.5" not in json.dumps(d3)

    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    for code in ("WITHINGS_API_ERROR", "OAUTH_TOKEN_REFRESH_FAILED"):
        assert f"{code}:" in en_text
        assert f"{code}:" in nb_text


def test_a3_table_rebuild_migrations_are_atomic_and_clean_orphaned_temp_tables(tmp_path: Path):
    import app.db as db_mod

    # 1) Legacy DB with orphaned daily_health_v3 left over -> init_db must succeed with data intact
    db1 = tmp_path / "orphan_v3.db"
    conn = sqlite3.connect(str(db1))
    conn.executescript(
        """
        CREATE TABLE daily_health (
            date TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'garmin_api',
            steps INTEGER DEFAULT 0,
            step_goal INTEGER DEFAULT 10000,
            resting_hr INTEGER,
            PRIMARY KEY (date, source)
        );
        CREATE TABLE daily_health_v3 (stale INTEGER);
        INSERT INTO daily_health (date, source, steps, step_goal, resting_hr)
        VALUES ('2026-10-01', 'garmin_api', 9123, 10000, 52);
        """
    )
    conn.commit()
    conn.close()

    db_mod.init_db(db1)

    with sqlite3.connect(str(db1)) as check:
        check.row_factory = sqlite3.Row
        tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "daily_health_v3" not in tables
        row = check.execute("SELECT steps, resting_hr FROM daily_health WHERE date = '2026-10-01'").fetchone()
        assert row["steps"] == 9123
        assert row["resting_hr"] == 52

    # 2) Simulated crash mid-rebuild must roll back and leave NO orphaned daily_health_v3 table
    db2 = tmp_path / "crash_v3.db"
    conn2 = sqlite3.connect(str(db2))
    conn2.executescript(
        """
        CREATE TABLE daily_health (
            date TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'garmin_api',
            steps INTEGER DEFAULT 0,
            step_goal INTEGER DEFAULT 10000,
            resting_hr INTEGER,
            PRIMARY KEY (date, source)
        );
        INSERT INTO daily_health (date, source, steps, step_goal, resting_hr)
        VALUES ('2026-10-02', 'garmin_api', 8000, 10000, 50);
        """
    )
    conn2.commit()
    conn2.close()

    orig_connect = db_mod._connect

    class _CrashingConn:
        def __init__(self, real):
            self._real = real

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._real.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._real, name)

        @property
        def isolation_level(self):
            return self._real.isolation_level

        @isolation_level.setter
        def isolation_level(self, val):
            self._real.isolation_level = val

        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO daily_health_v3" in sql:
                raise RuntimeError("Simulated crash mid-rebuild")
            return self._real.execute(sql, *args, **kwargs)

    with patch.object(db_mod, "_connect", side_effect=lambda p: _CrashingConn(orig_connect(p))):
        with pytest.raises(RuntimeError, match="Simulated crash mid-rebuild"):
            db_mod.init_db(db2)

    with sqlite3.connect(str(db2)) as check2:
        tables2 = {r[0] for r in check2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "daily_health_v3" not in tables2
        cnt = check2.execute("SELECT COUNT(*) FROM daily_health").fetchone()[0]
        assert cnt == 1


def test_a4_secret_salted_shifted_privacy_zone_and_route_planner_parity(make_app_client):
    from app.services.geo import haversine_m, resolve_privacy_zone

    # 1) Salt changes effective radius & shifted center, and shifted center != home while still covering home by >= r
    home = (60.0, 10.0)
    r_base = 300.0
    anchors_a, rad_a = resolve_privacy_zone([home], r_base, seed_id="act_1", salt="salt_alpha_1")
    anchors_b, rad_b = resolve_privacy_zone([home], r_base, seed_id="act_1", salt="salt_beta_2")
    assert rad_a != rad_b
    assert anchors_a[0] != home
    assert anchors_a[0] != anchors_b[0]
    shift_dist = haversine_m(home[0], home[1], anchors_a[0][0], anchors_a[0][1])
    assert 0.0 < shift_dist <= r_base / 2.0 + 1.0
    # Guarantee full home radius coverage: every point within r_base of home has dist <= r_base + shift_dist <= rad_a
    assert rad_a >= r_base + shift_dist - 0.5

    # 2) Salt never leaks in API responses, and route planner cuts beyond exact r_base
    client, db_mod = make_app_client()
    with client:
        # Lock the salt: the cut-off beyond r depends on the secret shift and jitter, so a fresh
        # random salt per run made the 305 m probes below fail now and then.
        fixed_salt = "a4" * 32
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
                (fixed_salt,),
            )
        client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 300.0},
        )
        status_json = json.dumps(client.get("/api/settings/status").json())
        assert "privacy_salt" not in status_json

        with db_mod.get_conn() as conn:
            salt_row = conn.execute("SELECT value FROM app_settings WHERE key = 'privacy_salt'").fetchone()
        assert salt_row is not None and len(salt_row["value"]) >= 32
        assert salt_row["value"] not in status_json

        # Probe /elevation-profile with points at 305 m in all 4 cardinal directions from home:
        # With exact r=300, ALL 4 points at 305 m would be sent externally.
        # With shifted center + salted radius (>= r + d), ALL 4 points at 305 m are inside the effective zone (excluded)!
        sent_elev: list[tuple[float, float]] = []

        async def fake_elev(coords):
            sent_elev.extend(coords)
            return [200.0 for _ in coords], "kartverket"

        dlat_305 = 305.0 / 111320.0
        dlon_305 = 305.0 / (111320.0 * 0.5)  # cos(60 deg) = 0.5
        coords_probe = [
            [10.0, round(60.0 + dlat_305, 7)],  # 305m N
            [10.0, round(60.0 - dlat_305, 7)],  # 305m S
            [round(10.0 + dlon_305, 7), 60.0],  # 305m E
            [round(10.0 - dlon_305, 7), 60.0],  # 305m W
            [10.03, 60.03],  # far outside
        ]
        with patch("app.routers.routes.fetch_elevations_for_coords", side_effect=fake_elev):
            r_ele = client.post("/api/routes/elevation-profile", json={"coordinates": coords_probe})
        assert r_ele.status_code == 200
        # Only the far-outside point should be sent externally; none of the 305 m points right outside r=300!
        assert sent_elev == [(10.03, 60.03)]
