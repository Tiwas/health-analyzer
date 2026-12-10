import asyncio
import importlib
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


def _make_client(tmp_path: Path) -> tuple[TestClient, object, object]:
    db_file = tmp_path / "test_p3.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), cfg_mod, db_mod


def test_opentopodata_global_multidataset_default(tmp_path: Path):
    _, cfg_mod, _ = _make_client(tmp_path)
    assert "eudem25m" in cfg_mod.settings.opentopodata_url
    assert "srtm30m" in cfg_mod.settings.opentopodata_url


def test_intervals_sync_fetches_gps_hr_and_power_streams(tmp_path: Path):
    client, _, db_mod = _make_client(tmp_path)
    with client:
        from app.services.providers import _sync_intervals

        class _FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
                self.is_success = 200 <= status_code < 300

            def raise_for_status(self):
                if not self.is_success:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        acts = [
            {
                "id": "i101",
                "name": "Intervals Tempo",
                "type": "Ride",
                "start_date": "2026-12-09T09:00:00Z",
                "elapsed_time": 1200,
                "moving_time": 1150,
                "distance": 8200,
                "total_elevation_gain": 120,
                "average_heartrate": 155,
                "icu_average_watts": 245,
            },
            {
                "id": "i102",
                "name": "Intervals Stream Err",
                "type": "Run",
                "start_date": "2026-12-08T10:00:00Z",
                "elapsed_time": 600,
                "distance": 2000,
            },
        ]
        streams_i101 = [
            {"type": "time", "data": [0, 30, 60]},
            {"type": "latlng", "data": [60.0, 60.005, 60.01], "data2": [10.0, 10.005, 10.01]},
            {"type": "altitude", "data": [100.0, 110.0, 125.0]},
            {"type": "heartrate", "data": [140, 155, 168]},
            {"type": "watts", "data": [220, 260, 285]},
            {"type": "cadence", "data": [85, 90, 92]},
        ]

        class _FakeClient:
            async def get(self, url, headers=None, params=None):
                if url.endswith("/wellness"):
                    return _FakeResp(200, [])
                if url.endswith("/activities"):
                    return _FakeResp(200, acts)
                if "/activity/i101/streams.json" in url:
                    return _FakeResp(200, streams_i101)
                if "/activity/i102/streams.json" in url:
                    return _FakeResp(404, {})
                raise AssertionError(f"Unexpected url {url}")

        summary = asyncio.run(_sync_intervals(_FakeClient(), "ikey", "2026-12-01", "2026-12-10"))
        assert summary["activities"] == 2
        assert summary.get("warnings")  # i102 stream miss surfaced

        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT id, has_gps FROM activities WHERE external_id = 'intervals_i101'").fetchone()
            trk = conn.execute("SELECT points_json FROM activity_tracks WHERE activity_id = ?", (row["id"],)).fetchone()
        assert row["has_gps"] == 1
        pts = json.loads(trk["points_json"])
        assert len(pts) == 3
        assert pts[1]["lat"] == pytest.approx(60.005)
        assert pts[1]["lon"] == pytest.approx(10.005)
        assert pts[1]["hr"] == 155
        assert pts[1]["power"] == 260
        assert pts[1]["ele_raw"] == 110.0


def test_run_writes_backend_port_file(tmp_path: Path):
    _, _, _ = _make_client(tmp_path)
    import app.run as run_mod

    port_file = tmp_path / "data" / ".backend_port"
    observed: list[str] = []

    def fake_uv_run(*args, **kwargs):
        observed.append(port_file.read_text(encoding="utf-8").strip())

    with (
        patch.object(run_mod, "BACKEND_PORT_FILE", port_file),
        patch.object(run_mod, "find_free_port", return_value=8007),
        patch.object(run_mod.uvicorn, "run", side_effect=fake_uv_run) as mock_uv,
    ):
        run_mod.main()

    assert observed == ["8007"]
    assert not port_file.exists()
    mock_uv.assert_called_once()


def test_demo_rows_excluded_when_personal_or_non_demo_exists_for_date(tmp_path: Path):
    client, _, db_mod = _make_client(tmp_path)
    with client:
        from app.services.priority import merge_daily_health_rows, merge_sleep_rows

        today_s = date.today().isoformat()
        # Same date has both personal watch health (without blood pressure) and leftover demo row (with bp_systolic=118)
        raw_health = [
            {"date": today_s, "source": "garmin_api", "steps": 9000, "resting_hr": 52},
            {"date": today_s, "source": "demo", "steps": 8000, "bp_systolic": 118, "bp_diastolic": 76},
        ]
        merged = merge_daily_health_rows(raw_health, priorities={"recovery": ["garmin_api", "demo"], "body": ["withings", "garmin_api", "demo"], "daily_activity": ["garmin_api", "demo"]})
        assert len(merged) == 1
        assert merged[0].get("bp_systolic") is None
        assert "demo" not in merged[0]["available_sources"]

        # In personal mode (api key set, non-demo activity/health present), /api/health/overview excludes demo
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT INTO daily_health (date, source, steps, resting_hr) VALUES (?, 'garmin_api', 7500, 50)",
                (today_s,),
            )
            conn.execute(
                "INSERT INTO daily_health (date, source, steps, bp_systolic, bp_diastolic) VALUES (?, 'demo', 8000, 118, 76)",
                (today_s,),
            )
        ov = client.get("/api/health/overview?days=30").json()
        assert ov["latest_health"].get("bp_systolic") is None


def test_oura_sleep_phases_and_withings_bp_pulse_exclusion(tmp_path: Path):
    client, _, db_mod = _make_client(tmp_path)
    with client:
        from app.services.providers import _sync_oura, _sync_withings

        class _FakeResp:
            def __init__(self, payload, status_code=200):
                self.status_code = status_code
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class _FakeOuraClient:
            async def get(self, url, headers=None, params=None):
                if url.endswith("/usercollection/sleep"):
                    return _FakeResp({
                        "data": [{
                            "day": "2026-12-09",
                            "bedtime_start": "2026-12-08T23:00:00+00:00",
                            "bedtime_end": "2026-12-09T06:30:00+00:00",
                            "total_sleep_duration": 25200,
                            "deep_sleep_duration": 5400,
                            "light_sleep_duration": 14400,
                            "rem_sleep_duration": 5400,
                            "awake_time": 600,
                            "sleep_phase_5_min": "11223341",
                        }]
                    })
                return _FakeResp({"data": []})

        asyncio.run(_sync_oura(_FakeOuraClient(), "oura_tok", "2026-12-08", "2026-12-09"))
        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT stages_json FROM sleep_records WHERE date = '2026-12-09' AND source = 'oura'").fetchone()
        stages = json.loads(row["stages_json"])
        assert len(stages) == 5  # runs: 11 (deep), 22 (light), 33 (rem), 4 (awake), 1 (deep)
        assert stages[0]["activityLevel"] == 0.0
        assert stages[1]["activityLevel"] == 1.0
        assert stages[2]["activityLevel"] == 2.0
        assert stages[3]["activityLevel"] == 3.0

        # Withings BP cuff pulse (type 11) must NOT write resting_hr
        class _FakeWithingsClient:
            async def post(self, url, headers=None, data=None):
                return _FakeResp({
                    "status": 0,
                    "body": {
                        "measuregrps": [{
                            "date": int(datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc).timestamp()),
                            "measures": [
                                {"type": 1, "value": 755, "unit": -1},   # 75.5 kg
                                {"type": 10, "value": 122, "unit": 0},   # sys 122
                                {"type": 9, "value": 78, "unit": 0},     # dia 78
                                {"type": 11, "value": 84, "unit": 0},    # BP cuff pulse (not resting HR!)
                            ],
                        }]
                    },
                })

        asyncio.run(_sync_withings(_FakeWithingsClient(), "w_tok", date(2026, 12, 8), date(2026, 12, 9)))
        with db_mod.get_conn() as conn:
            wrow = conn.execute("SELECT weight_kg, bp_systolic, resting_hr FROM daily_health WHERE date = '2026-12-09' AND source = 'withings'").fetchone()
        assert wrow["weight_kg"] == 75.5
        assert wrow["bp_systolic"] == 122
        assert wrow["resting_hr"] is None
