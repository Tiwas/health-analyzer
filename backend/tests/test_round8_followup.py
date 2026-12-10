from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx


def test_numbers_reject_huge_ints_and_non_canonical_dates():
    from app.services.numbers import parse_iso_date_prefix, strict_finite_number, validate_blood_pressure

    huge = 10**400
    assert strict_finite_number(huge) is None
    assert validate_blood_pressure(huge, 80) is None
    assert validate_blood_pressure(120, huge) is None

    assert parse_iso_date_prefix("2026-12-10") == "2026-12-10"
    assert parse_iso_date_prefix("2026-12-10T08:00:00") == "2026-12-10"
    # Python 3.11+ date.fromisoformat also accepts compact and ISO week dates; storage keys must be YYYY-MM-DD.
    assert parse_iso_date_prefix("20261210T08:00") is None
    assert parse_iso_date_prefix("2026-W50-1xyz") is None
    assert parse_iso_date_prefix("2026-02-30") is None
    assert parse_iso_date_prefix("__proto__x") is None


def test_garmin_aggregated_bp_entry_rejects_any_out_of_range_component():
    from app.services.garmin_api import GarminPersonalApiService

    daily_map: dict[str, dict] = {}

    def ensure_day(d_str: str) -> dict:
        return daily_map.setdefault(d_str, {"date": d_str, "source": "garmin_api"})

    payload = {
        "measurementSummaries": [
            # The mean of -400, 600 and 100 is 100, which is in range: every component must be checked on its own.
            {
                "startDate": "2026-10-02",
                "systolic": -400,
                "highSystolic": 600,
                "lowSystolic": 100,
                "diastolic": 70,
                "highDiastolic": 80,
                "lowDiastolic": 60,
            },
            {"startDate": "20261003T08:00", "highSystolic": 120, "lowSystolic": 118, "highDiastolic": 80, "lowDiastolic": 76},
            {"startDate": "2026-10-04", "highSystolic": 130, "lowSystolic": 120, "highDiastolic": 84, "lowDiastolic": 76},
        ]
    }

    counter = [0]
    GarminPersonalApiService._merge_range_health(payload, "blood_pressure", ensure_day, invalid_bp_counter=counter)

    assert sorted(daily_map) == ["2026-10-04"]
    assert (daily_map["2026-10-04"]["bp_systolic"], daily_map["2026-10-04"]["bp_diastolic"]) == (125, 80)
    assert counter[0] == 2


def test_intervals_sync_survives_huge_and_malformed_wellness_numbers(make_app_client):
    client, db_mod = make_app_client()
    with client:
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token)
                VALUES ('intervals', 'api_key', '', '', 'test-intervals-key')
                """
            )

        huge = 10**400
        wellness_payload = [
            {"id": "2026-10-01", "steps": 8000, "restingHR": 50, "systolic": 124, "diastolic": 80},
            {"id": "2026-10-02", "steps": 7000, "restingHR": 52, "systolic": huge, "diastolic": 80},
            {"id": "2026-10-03", "steps": 6500, "restingHR": 53, "weight": huge, "hrv": {"x": 1}},
            {"id": "2026-10-04", "steps": huge, "restingHR": 54, "spO2": float("inf"), "vo2max": 51},
            {"id": "2026-10-05", "steps": 5500, "restingHR": 55, "sleepSecs": "x", "sleepScore": huge},
            {"id": "2026-10-06", "steps": 5000, "restingHR": 56, "sleepSecs": 1e300},
            {"id": "2026-10-07", "steps": 4500, "restingHR": 57, "sleepSecs": 27000, "sleepScore": 81},
        ]

        def intervals_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/wellness"):
                # json.dumps writes inf as "Infinity", which Python's json.loads accepts, like a hostile provider could send.
                return httpx.Response(200, content=json.dumps(wellness_payload).encode("utf-8"))
            return httpx.Response(200, json=[])

        orig_async_client = httpx.AsyncClient

        def fake_intervals_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(intervals_handler)
            return orig_async_client(*args, **kwargs)

        with patch("app.services.providers.httpx.AsyncClient", side_effect=fake_intervals_client):
            r = client.post("/api/providers/intervals/sync?days_back=7")

        assert r.status_code == 200, r.text
        with db_mod.get_conn() as conn:
            health = {
                row["date"]: dict(row)
                for row in conn.execute(
                    "SELECT date, steps, resting_hr, hrv_ms, weight_kg, spo2_avg, bp_systolic, bp_diastolic, vo2_max "
                    "FROM daily_health WHERE source = 'intervals'"
                ).fetchall()
            }
            sleep = {
                row["date"]: (row["duration_sec"], row["sleep_score"])
                for row in conn.execute(
                    "SELECT date, duration_sec, sleep_score FROM sleep_records WHERE source = 'intervals'"
                ).fetchall()
            }

        # One bad value must not roll back the other days, and only the bad field is dropped.
        assert sorted(health) == [f"2026-10-0{i}" for i in range(1, 8)]
        assert (health["2026-10-01"]["bp_systolic"], health["2026-10-01"]["bp_diastolic"]) == (124, 80)
        assert (health["2026-10-02"]["steps"], health["2026-10-02"]["bp_systolic"]) == (7000, None)
        assert (health["2026-10-03"]["weight_kg"], health["2026-10-03"]["hrv_ms"], health["2026-10-03"]["resting_hr"]) == (
            None,
            None,
            53,
        )
        assert (health["2026-10-04"]["steps"], health["2026-10-04"]["spo2_avg"], health["2026-10-04"]["vo2_max"]) == (
            None,
            None,
            51,
        )
        assert "2026-10-05" not in sleep
        assert "2026-10-06" not in sleep
        assert sleep["2026-10-07"] == (27000, 81)


def test_auto_sync_tick_recovers_after_clock_jumps_backwards(make_app_client):
    from app.services.auto_sync import reset_auto_sync_loop_state, run_auto_sync_tick

    client, db_mod = make_app_client()
    with client:
        reset_auto_sync_loop_state()
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})
        client.put("/api/settings/auto-sync", json={"interval_hours": 3})

        mock_garmin_sync = AsyncMock(
            return_value={"activities_synced": 0, "health_days_synced": 0, "sleep_days_synced": 0, "errors": [], "warnings": []}
        )
        wrong_future = datetime(2027, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
        t0 = datetime(2026, 10, 10, 12, 0, 0, tzinfo=timezone.utc)

        def set_timestamps(value: datetime) -> None:
            with db_mod.get_conn() as conn:
                for key in ("last_auto_sync_at", "last_sync_at"):
                    conn.execute(
                        "INSERT INTO app_settings(key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, value.isoformat()),
                    )

        with patch("app.services.auto_sync.GarminPersonalApiService.sync_recent_data", new=mock_garmin_sync):
            # A tick runs while the clock is wrongly far in the future.
            assert asyncio.run(run_auto_sync_tick(now=wrong_future)) is True

            # The clock is corrected and the stored timestamps are sane again: the in-memory start lies in the future.
            set_timestamps(t0 - timedelta(hours=4))
            assert asyncio.run(run_auto_sync_tick(now=t0)) is True
            assert asyncio.run(run_auto_sync_tick(now=t0 + timedelta(minutes=1))) is False

            # Stored timestamps from the wrong clock lie in the future too: that must not block auto-sync either.
            reset_auto_sync_loop_state()
            set_timestamps(wrong_future)
            assert asyncio.run(run_auto_sync_tick(now=t0 + timedelta(hours=5))) is True

        assert mock_garmin_sync.call_count == 3


def test_background_loop_stub_survives_reloading_main():
    import importlib

    import app.main as main_mod

    importlib.reload(main_mod)
    assert main_mod.auto_sync_loop.__name__ == "_noop_auto_sync_loop"


def test_invalid_home_coordinates_are_not_written_to_the_log(make_app_client, caplog):
    from app.services.privacy import load_privacy_settings

    client, db_mod = make_app_client()
    with client:
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES ('privacy_settings', ?)",
                (json.dumps({"enabled": True, "home_lat": 59.912345, "home_lon": None, "radius_m": 500}),),
            )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="app.services.privacy"):
            cfg = load_privacy_settings()

    assert cfg["enabled"] is True
    assert cfg["home_lat"] is None
    assert any("home coordinates" in rec.getMessage() for rec in caplog.records)
    assert "59.912345" not in caplog.text
