from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest


def test_garmin_blood_pressure_range_parsing_and_persistence(make_app_client):
    from app.services.garmin_api import GarminPersonalApiService

    client, db_mod = make_app_client()
    with client:
        daily_map: dict[str, dict] = {}

        def ensure_day(d_str: str) -> dict:
            return daily_map.setdefault(d_str, {"date": d_str, "source": "garmin_api"})

        # 1) Detailed measurements array (averages multiple readings on the same day)
        payload_detailed = {
            "measurementSummaries": [
                {
                    "startDate": "2026-10-01",
                    "endDate": "2026-10-01",
                    "highSystolic": 130,
                    "lowSystolic": 120,
                    "highDiastolic": 82,
                    "lowDiastolic": 76,
                    "measurements": [
                        {"measurementTimestampLocal": "2026-10-01T08:00:00.000", "systolic": 120, "diastolic": 76},
                        {"measurementTimestampLocal": "2026-10-01T20:00:00.000", "systolic": 130, "diastolic": 82},
                    ],
                },
                # 2) Summary-only entry (no measurements array)
                {
                    "startDate": "2026-10-02",
                    "endDate": "2026-10-02",
                    "highSystolic": 124,
                    "lowSystolic": 118,
                    "highDiastolic": 80,
                    "lowDiastolic": 74,
                },
            ]
        }

        GarminPersonalApiService._merge_range_health(payload_detailed, "blood_pressure", ensure_day)
        assert daily_map["2026-10-01"]["bp_systolic"] == 125
        assert daily_map["2026-10-01"]["bp_diastolic"] == 79
        assert daily_map["2026-10-02"]["bp_systolic"] == 121
        assert daily_map["2026-10-02"]["bp_diastolic"] == 77

        with db_mod.get_conn() as conn:
            for d_str, row in daily_map.items():
                GarminPersonalApiService._upsert_daily_health(conn, d_str, row)
            r1 = conn.execute(
                "SELECT bp_systolic, bp_diastolic FROM daily_health WHERE date = '2026-10-01' AND source = 'garmin_api'"
            ).fetchone()
            r2 = conn.execute(
                "SELECT bp_systolic, bp_diastolic FROM daily_health WHERE date = '2026-10-02' AND source = 'garmin_api'"
            ).fetchone()
        assert (r1["bp_systolic"], r1["bp_diastolic"]) == (125, 79)
        assert (r2["bp_systolic"], r2["bp_diastolic"]) == (121, 77)


@pytest.mark.parametrize("bp_status", [403, 404])
def test_garmin_blood_pressure_403_404_handled_gracefully_without_sync_error(make_app_client, bp_status):
    client, _ = make_app_client()
    with client:
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/token"):
                return httpx.Response(200, text="eyJhbGciOiJub25lIn0.eyJleHAiOjQxMDI0NDQ4MDB9.")
            if "/bloodpressure-service/" in path:
                return httpx.Response(bp_status, text="Unavailable")
            if "/activitylist-service/" in path:
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[])

        orig_async_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return orig_async_client(*args, **kwargs)

        with (
            patch.dict("sys.modules", {"garmin_personal_api": None}),
            patch("app.services.garmin_api.httpx.AsyncClient", side_effect=fake_client),
        ):
            r = client.post("/api/settings/sync", json={"days_back": 3, "include_fit_files": False})

        assert r.status_code == 200
        body = r.json()
        assert body["errors"] == []


def test_auto_sync_settings_validation_due_logic_and_sync_all(make_app_client):
    from app.services.auto_sync import is_auto_sync_due

    client, db_mod = make_app_client()
    with client:
        # 1) Default status has auto_sync disabled
        st = client.get("/api/settings/status").json()
        assert st["auto_sync"]["interval_hours"] == 0
        assert st["auto_sync"]["next_auto_sync_at"] is None
        assert st["any_source_connected"] is False

        # 2) Invalid intervals rejected with 422
        assert client.put("/api/settings/auto-sync", json={"interval_hours": 5}).status_code == 422
        assert client.put("/api/settings/auto-sync", json={"interval_hours": -1}).status_code == 422

        # 3) Valid interval persists and reports next_auto_sync_at
        r_set = client.put("/api/settings/auto-sync", json={"interval_hours": 6})
        assert r_set.status_code == 200
        assert r_set.json()["interval_hours"] == 6

        # 4) Deterministic due check
        fixed_now = datetime(2026, 10, 10, 12, 0, 0, tzinfo=timezone.utc)
        assert is_auto_sync_due(now=fixed_now) is True  # never synced yet

        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('last_auto_sync_at', ?)",
                ("2026-10-10T10:00:00+00:00",),
            )
        assert is_auto_sync_due(now=fixed_now) is False  # only 2h ago (< 6h)

        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('last_auto_sync_at', ?)",
                ("2026-10-10T05:59:00+00:00",),
            )
        assert is_auto_sync_due(now=fixed_now) is True  # > 6h ago

        # 5) POST /api/settings/sync-all syncs Garmin + connected provider and hides raw exception text
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token, refresh_token, expires_at)
                VALUES ('oura', 'oauth2', 'cid', 'csec', 'tok', 'rtok', '2099-01-01T00:00:00+00:00')
                """
            )

        st2 = client.get("/api/settings/status").json()
        assert st2["any_source_connected"] is True

        with (
            patch(
                "app.services.auto_sync.GarminPersonalApiService.sync_recent_data",
                new=AsyncMock(return_value={"activities_synced": 1, "health_days_synced": 2, "sleep_days_synced": 2, "errors": [], "warnings": []}),
            ),
            patch(
                "app.services.auto_sync.sync_provider",
                new=AsyncMock(side_effect=httpx.ConnectError("secret-internal-token-xyz")),
            ),
        ):
            r_all = client.post("/api/settings/sync-all", json={"days_back": 7, "include_fit_files": False})

        assert r_all.status_code == 200
        res = r_all.json()
        assert "garmin_api" in res["synced_sources"]
        assert len(res["errors"]) == 1
        assert res["errors"][0]["params"]["reason"] == "ConnectError"
        assert "secret-internal-token-xyz" not in json.dumps(res)
        assert res["last_sync_at"] is not None


def test_sync_all_skips_source_when_lock_is_held(make_app_client):
    from app.services.auto_sync import get_sync_lock, sync_all_connected

    client, _ = make_app_client()
    with client:
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})
        mock_garmin = AsyncMock()

        async def _run_with_held_lock():
            lock = get_sync_lock("garmin")
            async with lock:
                with patch("app.services.auto_sync.GarminPersonalApiService.sync_recent_data", new=mock_garmin):
                    return await sync_all_connected(days_back=7, include_fit_files=False)

        result = asyncio.run(_run_with_held_lock())
        assert "garmin_api" in result["skipped_sources"]
        assert "garmin_api" not in result["synced_sources"]
        assert mock_garmin.call_count == 0
