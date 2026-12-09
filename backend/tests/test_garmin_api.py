import base64
import importlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.services.garmin_api import GarminPersonalApiService, _decode_jwt_exp


def _fake_jwt(exp: int = 1_900_000_000) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


@pytest.mark.anyio
async def test_raw_jwt_token_exchange_without_json():
    jwt = _fake_jwt()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/personal-api-key/token"):
            assert request.headers["Authorization"] == "ApiKey GCDC_TEST_KEY"
            # Official Garmin endpoint returns raw JWT string, not JSON
            return httpx.Response(200, text=jwt)
        return httpx.Response(404)

    svc = GarminPersonalApiService(api_key="GCDC_TEST_KEY", base_url="https://personal.connectapi.garmin.com")

    with patch.dict("sys.modules", {"garmin_personal_api": None}):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tok = await svc.obtain_bearer_token(client)
            assert tok == jwt
            assert int(_decode_jwt_exp(tok).timestamp()) == 1_900_000_000


def test_merge_nested_daily_summaries_and_unwrapped_sleep():
    daily_map: dict[str, dict] = {}
    ensure = lambda d: daily_map.setdefault(d, {"date": d, "source": "garmin_api"})

    GarminPersonalApiService._merge_range_health(
        {
            "data": [
                {
                    "calendarDate": "2026-12-09",
                    "movement": {"steps": {"value": 11200, "goal": 10000}},
                    "calories": {"burnedActive": 540, "burnedTotal": 2400},
                    "heartRate": {"minValue": 44, "maxValue": 165, "restingValue": 48},
                    "stress": {"avgLevel": 25, "maxLevel": 72},
                    "bodyBattery": {"minValue": 18, "maxValue": 88, "chargedValue": 65, "drainedValue": 55},
                    "respiration": {"avgValue": 14.2},
                    "pulseOx": {"avgValue": 97.1},
                }
            ]
        },
        "daily_summaries",
        ensure,
    )
    row = daily_map["2026-12-09"]
    assert row["steps"] == 11200
    assert row["resting_hr"] == 48
    assert row["body_battery_high"] == 88
    assert row["stress_avg"] == 25
    assert row["spo2_avg"] == 97.1


@pytest.mark.anyio
async def test_upsert_preserves_gps_and_sleep_stages_on_metadata_sync(tmp_path: Path):
    db_file = tmp_path / "test_garmin_sync.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"

    import app.config as cfg_mod
    import app.db as db_mod
    import app.services.garmin_api as garmin_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(garmin_mod)
    db_mod.init_db()

    svc = garmin_mod.GarminPersonalApiService(api_key="GCDC_TEST_KEY", base_url="https://personal.connectapi.garmin.com")

    # Seed an activity with an existing GPS track and sleep record with stages
    with db_mod.get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO activities (
                external_id, source, device_name, device_type, name, activity_type,
                start_time, duration_sec, distance_m, has_gps
            ) VALUES ('garmin_999', 'garmin_api', 'fenix8', 'watch', 'Run', 'running', '2026-12-08T10:00:00Z', 1800, 5000, 1)
            """
        )
        conn.execute(
            "INSERT INTO activity_tracks (activity_id, track_name, track_role, color, points_json, waypoints_json, stats_json) "
            "VALUES (?, 'Main', 'primary', '#22c55e', '[{\"lat\":60.0,\"lon\":10.0}]', '[]', '{}')",
            (cur.lastrowid,),
        )

    svc._upsert_sleep(
        "2026-12-01",
        {"dailySleepDTO": {"sleepTimeSeconds": 25000, "deepSleepSeconds": 5000}, "sleepLevels": [{"activityLevel": 1}]},
    )
    # Summary sync without sleepLevels should retain existing stages_json
    svc._upsert_sleep(
        "2026-12-01",
        {"dailySleepDTO": {"sleepTimeSeconds": 25200, "deepSleepSeconds": 5100}},
    )

    async with httpx.AsyncClient() as client:
        await svc._upsert_api_activity(
            client,
            {"activityId": 999, "activityName": "Run Updated", "activityType": {"typeKey": "running"}, "duration": 1810, "distance": 5050},
            include_fit_files=False,
        )

    with db_mod.get_conn() as conn:
        act = conn.execute("SELECT has_gps, name FROM activities WHERE external_id = 'garmin_999'").fetchone()
        sl = conn.execute("SELECT stages_json FROM sleep_records WHERE date = '2026-12-01' AND source = 'garmin_api'").fetchone()
        assert act["has_gps"] == 1
        assert act["name"] == "Run Updated"
        assert json.loads(sl["stages_json"]) == [{"activityLevel": 1}]
