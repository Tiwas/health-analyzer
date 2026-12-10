from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest


def test_a1_privacy_missing_or_non_bool_enabled_fails_closed(make_app_client, caplog):
    from app.services.privacy import load_privacy_settings

    client, db_mod = make_app_client()
    with client:
        # Lock salt deterministically
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_salt', ?)",
                ("a" * 64,),
            )

        bad_payloads = [
            {},
            {"enabled": None},
            {"enabled": 0},
            {"home_lat": 59.9, "home_lon": 10.7, "radius_m": 500},
            {"enabled": "false", "home_lat": 59.9, "home_lon": 10.7, "radius_m": 500},
        ]
        for payload in bad_payloads:
            caplog.clear()
            with db_mod.get_conn() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_settings', ?)",
                    (json.dumps(payload),),
                )
            with caplog.at_level(logging.WARNING, logger="app.services.privacy"):
                cfg = load_privacy_settings()
            assert cfg["enabled"] is True, f"Expected fail-closed enabled=True for payload {payload!r}"
            assert any(rec.levelno == logging.WARNING for rec in caplog.records), (
                f"Expected warning log for invalid enabled in payload {payload!r}"
            )

        # Explicit JSON false disables privacy zone cleanly
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_settings', ?)",
                (json.dumps({"enabled": False, "home_lat": 59.9, "home_lon": 10.7, "radius_m": 500}),),
            )
        cfg_off = load_privacy_settings()
        assert cfg_off["enabled"] is False
        assert cfg_off["home_lat"] == pytest.approx(59.9)
        assert cfg_off["home_lon"] == pytest.approx(10.7)
        assert cfg_off["radius_m"] == pytest.approx(500.0)


def test_a2_background_auto_sync_does_not_switch_demo_mode_but_manual_sync_all_does(make_app_client):
    from app.services.auto_sync import reset_auto_sync_loop_state, run_auto_sync_tick

    client, db_mod = make_app_client(seed_demo=True)
    with client:
        reset_auto_sync_loop_state()
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})
        client.put("/api/settings/auto-sync", json={"interval_hours": 1})

        # Confirm starting in demo mode without user override
        with db_mod.get_conn() as conn:
            mode_before = conn.execute("SELECT value FROM app_settings WHERE key = 'data_mode'").fetchone()
            user_set = conn.execute("SELECT value FROM app_settings WHERE key = 'data_mode_user_set'").fetchone()
        assert mode_before is None or mode_before["value"] == "demo"
        assert user_set is None

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/token"):
                return httpx.Response(200, text="eyJhbGciOiJub25lIn0.eyJleHAiOjQxMDI0NDQ4MDB9.")
            if "/usersummary-service/stats/steps/daily/" in path:
                return httpx.Response(200, json=[{"calendarDate": "2026-10-05", "totalSteps": 9123, "stepGoal": 10000}])
            return httpx.Response(200, json=[])

        orig_async_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return orig_async_client(*args, **kwargs)

        t0 = datetime(2026, 10, 10, 12, 0, 0, tzinfo=timezone.utc)
        with (
            patch.dict("sys.modules", {"garmin_personal_api": None}),
            patch("app.services.garmin_api.httpx.AsyncClient", side_effect=fake_client),
        ):
            ran = asyncio.run(run_auto_sync_tick(now=t0))

        assert ran is True
        # Data was stored, yet data_mode remained 'demo'
        with db_mod.get_conn() as conn:
            row = conn.execute(
                "SELECT steps FROM daily_health WHERE date = '2026-10-05' AND source = 'garmin_api'"
            ).fetchone()
        assert row is not None and row["steps"] == 9123
        assert client.get("/api/settings/status").json()["data_mode"] == "demo"

        # Now manual POST /api/settings/sync-all under the same demo state switches to 'personal'
        with (
            patch.dict("sys.modules", {"garmin_personal_api": None}),
            patch("app.services.garmin_api.httpx.AsyncClient", side_effect=fake_client),
        ):
            r = client.post("/api/settings/sync-all", json={"days_back": 3, "include_fit_files": False})

        assert r.status_code == 200
        assert client.get("/api/settings/status").json()["data_mode"] == "personal"


def test_a3_auto_sync_tick_throttles_in_memory_even_when_timestamp_write_fails(make_app_client, caplog):
    from contextlib import contextmanager
    import sqlite3
    from app import config
    from app.services import auto_sync
    from app.services.auto_sync import (
        log_invalid_auto_sync_env_config,
        reset_auto_sync_loop_state,
        run_auto_sync_tick,
    )

    client, db_mod = make_app_client()
    with client:
        reset_auto_sync_loop_state()
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})

        t0 = datetime(2026, 10, 10, 12, 0, 0, tzinfo=timezone.utc)
        mock_garmin_sync = AsyncMock(
            return_value={"activities_synced": 1, "health_days_synced": 1, "sleep_days_synced": 0, "errors": [], "warnings": []}
        )

        # With interval=0, tick never starts a sync
        with patch("app.services.auto_sync.GarminPersonalApiService.sync_recent_data", new=mock_garmin_sync):
            assert asyncio.run(run_auto_sync_tick(now=t0)) is False
        assert mock_garmin_sync.call_count == 0

        # Enable 3h interval
        client.put("/api/settings/auto-sync", json={"interval_hours": 3})

        # Simulate DB failure specifically when writing last_auto_sync_at
        real_get_conn = db_mod.get_conn

        class _FailingTimestampConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                if "last_auto_sync_at" in sql and "INSERT" in sql.upper():
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def flaky_get_conn():
            with real_get_conn() as c:
                yield _FailingTimestampConn(c)

        with (
            patch.object(auto_sync, "get_conn", flaky_get_conn),
            patch("app.services.auto_sync.GarminPersonalApiService.sync_recent_data", new=mock_garmin_sync),
        ):
            assert asyncio.run(run_auto_sync_tick(now=t0)) is True
            assert asyncio.run(run_auto_sync_tick(now=t0 + timedelta(minutes=1))) is False
            assert asyncio.run(run_auto_sync_tick(now=t0 + timedelta(hours=2, minutes=59))) is False
            # After full interval_hours, it starts again
            assert asyncio.run(run_auto_sync_tick(now=t0 + timedelta(hours=3))) is True
        assert mock_garmin_sync.call_count == 2

        # Startup warning for invalid AUTO_SYNC_INTERVAL_HOURS env setting
        caplog.clear()
        with patch.object(config.settings, "auto_sync_interval_hours", 5):
            with caplog.at_level(logging.WARNING, logger="app.services.auto_sync"):
                log_invalid_auto_sync_env_config()
        assert any("AUTO_SYNC_INTERVAL_HOURS" in rec.message for rec in caplog.records)


def test_a4_blood_pressure_validation_garmin_and_intervals(make_app_client, caplog):
    from app.services.garmin_api import GarminPersonalApiService

    client, db_mod = make_app_client()
    with client:
        # 1) Garmin mixed valid + invalid readings
        daily_map: dict[str, dict] = {}

        def ensure_day(d_str: str) -> dict:
            return daily_map.setdefault(d_str, {"date": d_str, "source": "garmin_api"})

        garmin_payload = {
            "measurementSummaries": [
                {
                    "startDate": "2026-10-01",
                    "measurements": [
                        {"measurementTimestampLocal": "2026-10-01T08:00:00", "systolic": 122, "diastolic": 78},
                        {"measurementTimestampLocal": "2026-10-01T09:00:00", "systolic": True, "diastolic": False},
                        {"measurementTimestampLocal": "2026-10-01T10:00:00", "systolic": "120", "diastolic": "80"},
                        {"measurementTimestampLocal": "2026-10-01T11:00:00", "systolic": -400, "diastolic": 70},
                        {"measurementTimestampLocal": "2026-10-01T12:00:00", "systolic": 1e300, "diastolic": 75},
                        {"measurementTimestampLocal": "2026-10-01T13:00:00", "systolic": float("inf"), "diastolic": 75},
                        {"measurementTimestampLocal": "2026-10-01T14:00:00", "systolic": 110, "diastolic": 110},
                        {"measurementTimestampLocal": "__proto__x", "systolic": 120, "diastolic": 80},
                    ],
                },
                {
                    "startDate": "not-a-date",
                    "highSystolic": 120,
                    "lowSystolic": 118,
                    "highDiastolic": 80,
                    "lowDiastolic": 76,
                },
            ]
        }

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="app.services.garmin_api"):
            GarminPersonalApiService._merge_range_health(garmin_payload, "blood_pressure", ensure_day)

        assert list(daily_map.keys()) == ["2026-10-01"]
        assert daily_map["2026-10-01"]["bp_systolic"] == 122
        assert daily_map["2026-10-01"]["bp_diastolic"] == 78
        assert len(caplog.records) == 1
        assert "-400" not in caplog.records[0].message
        assert "122" not in caplog.records[0].message

        with db_mod.get_conn() as conn:
            GarminPersonalApiService._upsert_daily_health(conn, "2026-10-01", daily_map["2026-10-01"])
            saved = conn.execute(
                "SELECT bp_systolic, bp_diastolic FROM daily_health WHERE date = '2026-10-01' AND source = 'garmin_api'"
            ).fetchone()
        assert (saved["bp_systolic"], saved["bp_diastolic"]) == (122, 78)

        # 2) Intervals.icu wellness mixed valid + invalid BP readings
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token)
                VALUES ('intervals', 'api_key', '', '', 'test-intervals-key')
                """
            )

        wellness_payload = [
            {"id": "2026-10-01", "steps": 8000, "restingHR": 50, "systolic": 124, "diastolic": 80},
            {"id": "2026-10-02", "steps": 7000, "restingHR": 52, "systolic": -400, "diastolic": 70},
            {"id": "2026-10-03", "steps": 6500, "systolic": True, "diastolic": False},
            {"id": "2026-10-04", "steps": 6000, "systolic": "120", "diastolic": "80"},
            {"id": "2026-10-05", "steps": 5500, "systolic": 1e300, "diastolic": 80},
            {"id": "2026-10-06", "steps": 5000, "systolic": 90, "diastolic": 95},
            {"id": "__proto__x", "steps": 4000, "systolic": 120, "diastolic": 80},
        ]

        def intervals_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/wellness"):
                return httpx.Response(200, json=wellness_payload)
            return httpx.Response(200, json=[])

        orig_async_client = httpx.AsyncClient

        def fake_intervals_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(intervals_handler)
            return orig_async_client(*args, **kwargs)

        caplog.clear()
        with (
            patch("app.services.providers.httpx.AsyncClient", side_effect=fake_intervals_client),
            caplog.at_level(logging.WARNING, logger="app.services.providers"),
        ):
            r = client.post("/api/providers/intervals/sync?days_back=7")

        assert r.status_code == 200
        with db_mod.get_conn() as conn:
            rows = {
                row["date"]: (row["steps"], row["bp_systolic"], row["bp_diastolic"])
                for row in conn.execute(
                    "SELECT date, steps, bp_systolic, bp_diastolic FROM daily_health WHERE source = 'intervals'"
                ).fetchall()
            }
        assert "__proto__x" not in rows
        assert rows["2026-10-01"] == (8000, 124, 80)
        # Other metrics preserved even when BP was invalid
        assert rows["2026-10-02"] == (7000, None, None)
        assert rows["2026-10-03"] == (6500, None, None)
        assert rows["2026-10-04"] == (6000, None, None)
        assert rows["2026-10-05"] == (5500, None, None)
        assert rows["2026-10-06"] == (5000, None, None)
        assert len(caplog.records) == 1
        assert "-400" not in caplog.records[0].message
        assert "124" not in caplog.records[0].message
