import importlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient


def _make_client(tmp_path: Path, *, alpha_dog_names: str = "") -> tuple[TestClient, object]:
    db_file = tmp_path / "test_p2.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")
    if alpha_dog_names:
        os.environ["ALPHA_DOG_NAMES"] = alpha_dog_names
    else:
        os.environ.pop("ALPHA_DOG_NAMES", None)

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), db_mod


def test_garmin_utc_timezone_overlap_with_gpx(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        from app.services.garmin_api import GarminPersonalApiService
        from app.services.priority import detect_and_resolve_overlaps

        svc = GarminPersonalApiService()

        # Simulate Garmin activity with 08:00 GMT and 09:00 local (Norway UTC+1)
        item = {
            "activityId": 9991,
            "activityName": "Morning Run",
            "activityType": {"typeKey": "running"},
            "startTimeGMT": "2026-12-09 08:00:00",
            "startTimeLocal": "2026-12-09 09:00:00",
            "duration": 1800,
            "movingDuration": 1800,
            "distance": 5000,
            "hasPolyline": False,
        }

        import asyncio
        asyncio.run(svc._upsert_api_activity(None, item, include_fit_files=False))

        # Upload concurrent Alpha GPX at 08:00:00Z
        gpx = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Garmin Alpha">
  <trk><name>Handler</name><trkseg>
    <trkpt lat="60.0" lon="10.0"><ele>100</ele><time>2026-12-09T08:00:00Z</time></trkpt>
    <trkpt lat="60.02" lon="10.02"><ele>120</ele><time>2026-12-09T08:30:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        r_up = client.post(
            "/api/activities/upload",
            files={"file": ("alpha_run.gpx", gpx.encode("utf-8"), "application/gpx+xml")},
        )
        assert r_up.status_code == 200

        with db_mod.get_conn() as conn:
            detect_and_resolve_overlaps(conn)
            rows = conn.execute(
                "SELECT id, source, start_time, overlap_group_id, is_duplicate_hidden FROM activities ORDER BY id"
            ).fetchall()

        assert len(rows) == 2
        groups = {r["overlap_group_id"] for r in rows}
        assert len(groups) == 1 and None not in groups
        assert sum(r["is_duplicate_hidden"] for r in rows) == 1
        garmin_row = next(r for r in rows if r["source"] == "garmin_api")
        assert garmin_row["start_time"].startswith("2026-12-09T08:00:00")


def test_strava_start_time_matches_first_trackpoint_utc_and_errors_surfaced(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        from app.services.providers import _sync_strava

        activity_payload = [
            {
                "id": 55501,
                "name": "Strava Ski",
                "sport_type": "NordicSki",
                "start_date": "2026-12-09T08:00:00Z",
                "start_date_local": "2026-12-09T09:00:00Z",
                "elapsed_time": 1800,
                "moving_time": 1700,
                "distance": 4500,
            },
            {
                "id": 55502,
                "name": "Strava Stream Fail",
                "sport_type": "Run",
                "start_date": "2026-12-08T10:00:00Z",
                "start_date_local": "2026-12-08T11:00:00Z",
                "elapsed_time": 1200,
                "distance": 3000,
            },
        ]
        streams_ok = {
            "latlng": {"data": [[60.0, 10.0], [60.01, 10.01]]},
            "altitude": {"data": [200, 210]},
            "time": {"data": [0, 600]},
        }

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

        class _FakeClient:
            async def get(self, url, headers=None, params=None):
                if url.endswith("/athlete/activities"):
                    p = (params or {}).get("page", 1)
                    return _FakeResp(200, activity_payload if p == 1 else [])
                if "/activities/55501/streams" in url:
                    return _FakeResp(200, streams_ok)
                if "/activities/55502/streams" in url:
                    raise RuntimeError("Rate limit streams")
                raise AssertionError(f"Unexpected url {url}")

        import asyncio
        summary = asyncio.run(_sync_strava(_FakeClient(), "tok", datetime(2026, 12, 1, tzinfo=timezone.utc).date()))

        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT id, start_time FROM activities WHERE external_id = 'strava_55501'").fetchone()
            trk = conn.execute("SELECT points_json FROM activity_tracks WHERE activity_id = ?", (row["id"],)).fetchone()

        pts = json.loads(trk["points_json"])
        assert datetime.fromisoformat(row["start_time"].replace("Z", "+00:00")) == datetime.fromisoformat(
            pts[0]["time"].replace("Z", "+00:00")
        )
        # Stream exception on 55502 must be surfaced in errors or warnings
        assert (summary.get("errors") or []) or (summary.get("warnings") or [])


def test_promote_persists_across_overlap_recompute_and_merge_robustness(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        from app.services.priority import detect_and_resolve_overlaps

        alpha_dir = tmp_path / "alpha"
        alpha_dir.mkdir(parents=True, exist_ok=True)
        gpx_a = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Garmin Watch">
  <trk><name>Primary Run</name><trkseg>
    <trkpt lat="60.0" lon="10.0"><time>2026-12-09T10:00:00Z</time></trkpt>
    <trkpt lat="60.01" lon="10.01"><time>2026-12-09T10:20:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        gpx_b = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Garmin Alpha">
  <trk><name>Dog Track</name><trkseg>
    <trkpt lat="60.001" lon="10.001"><time>2026-12-09T10:00:30Z</time></trkpt>
    <trkpt lat="60.015" lon="10.015"><time>2026-12-09T10:21:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        r1 = client.post("/api/activities/upload", files={"file": ("run.gpx", gpx_a.encode(), "application/gpx+xml")})
        r2 = client.post("/api/activities/upload", files={"file": ("dog.gpx", gpx_b.encode(), "application/gpx+xml")})
        id1, id2 = r1.json()["id"], r2.json()["id"]

        # Promote whichever was hidden
        with db_mod.get_conn() as conn:
            rows = conn.execute("SELECT id, is_duplicate_hidden FROM activities WHERE id IN (?, ?)", (id1, id2)).fetchall()
        hidden_id = next(r["id"] for r in rows if r["is_duplicate_hidden"])
        visible_id = id1 if hidden_id == id2 else id2

        assert client.post(f"/api/activities/{hidden_id}/promote").status_code == 200

        # Re-run overlap detection — promoted choice MUST stick
        with db_mod.get_conn() as conn:
            detect_and_resolve_overlaps(conn)
            r_h = conn.execute("SELECT is_duplicate_hidden FROM activities WHERE id = ?", (hidden_id,)).fetchone()
            r_v = conn.execute("SELECT is_duplicate_hidden FROM activities WHERE id = ?", (visible_id,)).fetchone()
        assert r_h["is_duplicate_hidden"] == 0
        assert r_v["is_duplicate_hidden"] == 1

        # Self-merge must return 400
        assert client.post(f"/api/activities/{hidden_id}/merge/{hidden_id}").status_code == 400

        # Double merge must NOT duplicate tracks
        m1 = client.post(f"/api/activities/{hidden_id}/merge/{visible_id}")
        assert m1.status_code == 200
        m2 = client.post(f"/api/activities/{hidden_id}/merge/{visible_id}")
        assert m2.status_code in (200, 400)
        with db_mod.get_conn() as conn:
            cnt = conn.execute("SELECT COUNT(*) AS c FROM activity_tracks WHERE activity_id = ?", (hidden_id,)).fetchone()["c"]
        assert cnt == 2


def test_folder_scan_runs_overlaps_keeps_name_on_force_and_preserves_merged_tracks(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        alpha_dir = tmp_path / "alpha"
        alpha_dir.mkdir(parents=True, exist_ok=True)
        scan_gpx = alpha_dir / "hunt.gpx"
        scan_gpx.write_text(
            """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Garmin Alpha">
  <trk><name>Handler</name><trkseg>
    <trkpt lat="60.1" lon="10.1"><time>2026-12-09T12:00:00Z</time></trkpt>
    <trkpt lat="60.11" lon="10.11"><time>2026-12-09T12:30:00Z</time></trkpt>
  </trkseg></trk>
</gpx>""",
            encoding="utf-8",
        )
        # Concurrent uploaded watch activity
        watch_gpx = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Garmin Forerunner">
  <trk><name>Watch</name><trkseg>
    <trkpt lat="60.1" lon="10.1"><time>2026-12-09T12:01:00Z</time></trkpt>
    <trkpt lat="60.11" lon="10.11"><time>2026-12-09T12:31:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        up_watch = client.post("/api/activities/upload", files={"file": ("watch.gpx", watch_gpx.encode(), "application/gpx+xml")})
        watch_id = up_watch.json()["id"]

        res_scan = client.post("/api/settings/scan-alpha-folder")
        assert res_scan.status_code == 200
        assert "hunt.gpx" in res_scan.json()["imported"]

        with db_mod.get_conn() as conn:
            rows = conn.execute("SELECT id, external_id, overlap_group_id, is_duplicate_hidden FROM activities").fetchall()
        hunt_row = next(r for r in rows if r["external_id"] == "folder_hunt.gpx")
        assert hunt_row["overlap_group_id"] is not None
        assert sum(r["is_duplicate_hidden"] for r in rows) == 1

        # Merge watch track onto hunt_row, rename hunt_row, then force rescan
        client.post(f"/api/activities/{hunt_row['id']}/merge/{watch_id}")
        with db_mod.get_conn() as conn:
            conn.execute("UPDATE activities SET name = 'Custom Hunt Name' WHERE id = ?", (hunt_row["id"],))

        res_force = client.post("/api/settings/scan-alpha-folder?force=true")
        assert res_force.status_code == 200
        with db_mod.get_conn() as conn:
            updated = conn.execute("SELECT name FROM activities WHERE id = ?", (hunt_row["id"],)).fetchone()
            trk_cnt = conn.execute("SELECT COUNT(*) AS c FROM activity_tracks WHERE activity_id = ?", (hunt_row["id"],)).fetchone()["c"]
        assert updated["name"] == "Custom Hunt Name"  # #12 preserved
        assert trk_cnt == 2  # #10 merged track preserved on force rescan


def test_track_role_word_boundaries_and_configurable_dog_names(tmp_path: Path):
    _make_client(tmp_path, alpha_dog_names="")
    from app.services.parsers import _detect_track_role

    assert _detect_track_role("Mesta", 0) == "primary"
    assert _detect_track_role("Mesta", 1) == "dog"
    assert _detect_track_role("Me", 0) == "handler"
    assert _detect_track_role("Fører", 1) == "handler"
    assert _detect_track_role("Hund 1", 0) == "dog"
    assert _detect_track_role("Kira", 0) == "primary"  # hardcoded name removed

    _make_client(tmp_path, alpha_dog_names="kira, rex")
    assert _detect_track_role("Kira", 0) == "dog"
    assert _detect_track_role("Rex", 0) == "dog"


def test_elevation_and_snapping_status_only_marked_when_external_succeeds(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        gpx = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Test">
  <trk><name>Trail</name><trkseg>
    <trkpt lat="60.0" lon="10.0"><ele>100</ele><time>2026-12-09T10:00:00Z</time></trkpt>
    <trkpt lat="60.01" lon="10.01"><ele>120</ele><time>2026-12-09T10:05:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        act_id = client.post("/api/activities/upload", files={"file": ("ele.gpx", gpx.encode(), "application/gpx+xml")}).json()["id"]

        async def fail_elev(coords):
            return [None for _ in coords], "raw_smoothed"

        async def fail_snap(pts, mode="snap_trail"):
            return pts, False, "Valhalla unavailable"

        with (
            patch("app.services.elevation.fetch_elevations_for_coords", side_effect=fail_elev),
            patch("app.routers.activities.snap_gps_track_valhalla", side_effect=fail_snap),
        ):
            r = client.post(
                f"/api/activities/{act_id}/correct",
                json={"correct_elevation": True, "position_mode": "snap_trail"},
            )
            assert r.status_code == 200

        detail = client.get(f"/api/activities/{act_id}").json()
        assert detail["is_elevation_corrected"] is False
        assert detail["is_snapped"] is False
        assert detail.get("elevation_provider") == "raw_smoothed"


def test_missing_start_time_sets_estimated_flag_and_warns_and_empty_steps_is_none(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        from app.services.priority import merge_daily_health_rows

        # GPX with no <time> tags
        gpx_no_time = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Test">
  <trk><name>NoTime</name><trkseg>
    <trkpt lat="60.0" lon="10.0"><ele>100</ele></trkpt>
    <trkpt lat="60.01" lon="10.01"><ele>110</ele></trkpt>
  </trkseg></trk>
</gpx>"""
        up = client.post("/api/activities/upload", files={"file": ("notime.gpx", gpx_no_time.encode(), "application/gpx+xml")})
        assert up.status_code == 200
        body = up.json()
        assert body.get("warnings")
        detail = client.get(f"/api/activities/{body['id']}").json()
        assert detail["start_time_estimated"] is True

        # Days without step data must have steps=None and step_goal=None
        merged = merge_daily_health_rows(
            [{"date": "2026-12-09", "source": "withings", "weight_kg": 75.2, "steps": None, "step_goal": None}],
            priorities={"daily_activity": ["garmin_api", "withings"], "body": ["withings", "garmin_api"]},
        )
        assert len(merged) == 1
        assert merged[0]["steps"] is None
        assert merged[0]["step_goal"] is None


def test_garmin_sync_surfaces_skipped_health_sleep_and_fit_errors(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        from app.services.garmin_api import GarminPersonalApiService

        svc = GarminPersonalApiService(api_key="GCDC_TEST")

        async def fake_obtain(client):
            return "bearer"

        async def fake_get_json(client, path, params=None):
            if "activities/search" in path:
                return [
                    {
                        "activityId": 77,
                        "activityName": "Run",
                        "activityType": {"typeKey": "running"},
                        "startTimeGMT": "2026-12-09 08:00:00",
                        "hasPolyline": True,
                    }
                ]
            if "dailySleepSummariesByDate" in path or "fitnessage" in path or "dailySleep" in path:
                raise RuntimeError("Upstream 500")
            return []

        async def fake_get_bytes(client, path):
            raise RuntimeError("FIT download 403")

        with (
            patch.object(svc, "obtain_bearer_token", side_effect=fake_obtain),
            patch.object(svc, "_get_json", side_effect=fake_get_json),
            patch.object(svc, "_get_bytes", side_effect=fake_get_bytes),
        ):
            import asyncio
            summary = asyncio.run(svc.sync_recent_data(days_back=2, include_fit_files=True))

        assert summary["activities_synced"] == 1
        assert len(summary.get("warnings") or summary.get("errors") or []) >= 2
