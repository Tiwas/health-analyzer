import base64
import json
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
