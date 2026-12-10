from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


def test_a1_kartverket_elevation_uses_get_not_post() -> None:
    """A1: Kartverket /hoydedata/v1/punkt only accepts GET; POST returns 405."""
    from app.services.elevation import fetch_elevations_for_coords

    methods_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "geonorge.no" in str(request.url):
            methods_seen.append(request.method)
            if request.method != "GET":
                return httpx.Response(405, text="Method Not Allowed")
            assert "punkter" in request.url.params
            assert request.url.params.get("koordsys") == "4326"
            pts = json.loads(request.url.params["punkter"])
            return httpx.Response(200, json={"punkter": [{"x": p[0], "y": p[1], "z": 312.5} for p in pts]})
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    with patch("app.services.elevation.httpx.AsyncClient", side_effect=_patched_client):
        elevs, provider = asyncio.run(fetch_elevations_for_coords([(10.75, 59.91), (10.76, 59.92)]))

    assert methods_seen == ["GET"]
    assert provider == "kartverket"
    assert elevs == [312.5, 312.5]


def test_a2_mutual_merge_cycle_rejected_with_400(make_app_client) -> None:
    """A2: Merging B into A, promoting B, then merging A into B must fail with 400 MERGE_CYCLE."""
    client, db_mod = make_app_client()
    with client:
        with db_mod.get_conn() as conn:
            id_a = db_mod.upsert_activity(
                conn,
                external_id="a_watch",
                source="garmin_api",
                device_name="Fenix",
                device_type="watch",
                name="Watch Run",
                activity_type="running",
                start_time="2026-10-01T08:00:00+00:00",
                duration_sec=1800,
                has_gps=True,
            )
            db_mod.replace_own_activity_tracks(
                conn,
                id_a,
                [{"track_name": "Route", "track_role": "primary", "color": "#22c55e", "points": [{"lat": 60.0, "lon": 10.0}], "waypoints": [], "stats": {}}],
            )
            id_b = db_mod.upsert_activity(
                conn,
                external_id="b_alpha",
                source="alpha_gpx",
                device_name="Alpha",
                device_type="alpha",
                name="Alpha Track",
                activity_type="hunting_dog_track",
                start_time="2026-10-01T08:01:00+00:00",
                duration_sec=1800,
                has_gps=True,
            )
            db_mod.replace_own_activity_tracks(
                conn,
                id_b,
                [{"track_name": "Dog", "track_role": "dog", "color": "#f97316", "points": [{"lat": 60.0, "lon": 10.0}], "waypoints": [], "stats": {}}],
            )

        r1 = client.post(f"/api/activities/{id_a}/merge/{id_b}")
        assert r1.status_code == 200
        r2 = client.post(f"/api/activities/{id_b}/promote")
        assert r2.status_code == 200
        r3 = client.post(f"/api/activities/{id_b}/merge/{id_a}")
        assert r3.status_code == 400
        assert r3.json()["detail"]["code"] == "MERGE_CYCLE"

        vis = client.get("/api/activities").json()
        vis_ids = {a["id"] for a in vis}
        assert vis_ids == {id_a, id_b}


def test_a3_strava_and_intervals_resync_preserve_corrections_and_skip_streams(make_app_client) -> None:
    """A3: Re-syncing Strava/Intervals activities that already have tracks must skip stream fetches and keep corrections."""
    client, db_mod = make_app_client()
    stream_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "strava.com/api/v3/athlete/activities" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 4242,
                        "name": "Morning Trail",
                        "sport_type": "TrailRun",
                        "start_date": "2026-10-01T08:00:00Z",
                        "elapsed_time": 1200,
                        "moving_time": 1150,
                        "distance": 4000,
                        "total_elevation_gain": 100,
                        "average_speed": 3.3,
                        "max_speed": 4.5,
                    }
                ],
            )
        if "strava.com/api/v3/activities/4242/streams" in url:
            stream_calls.append("strava")
            return httpx.Response(
                200,
                json={
                    "latlng": {"data": [[59.91, 10.75], [59.92, 10.76]]},
                    "altitude": {"data": [100.0, 150.0]},
                    "time": {"data": [0, 600]},
                },
            )
        if "intervals.icu/api/v1/athlete/0/wellness" in url:
            return httpx.Response(200, json=[])
        if "intervals.icu/api/v1/athlete/0/activities" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "i777",
                        "name": "Intervals Run",
                        "type": "Run",
                        "start_date": "2026-10-02T08:00:00Z",
                        "elapsed_time": 900,
                        "moving_time": 900,
                        "distance": 3000,
                    }
                ],
            )
        if "intervals.icu/api/v1/activity/i777/streams.json" in url:
            stream_calls.append("intervals")
            return httpx.Response(
                200,
                json=[
                    {"type": "latlng", "data": [59.91, 59.92], "data2": [10.75, 10.76]},
                    {"type": "altitude", "data": [100.0, 140.0]},
                    {"type": "time", "data": [0, 500]},
                ],
            )
        return httpx.Response(404)

    with client:
        from datetime import date
        from app.services.providers import _sync_intervals, _sync_strava

        async def _run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                await _sync_strava(http, "tok", date(2026, 9, 1))
                await _sync_intervals(http, "key", date(2026, 9, 1), date(2026, 10, 5))

        asyncio.run(_run())
        assert stream_calls == ["strava", "intervals"]

        # Mark both as elevation-corrected with corrected elevations on points
        with db_mod.get_conn() as conn:
            for ext in ("strava_4242", "intervals_i777"):
                row = conn.execute("SELECT id FROM activities WHERE external_id = ?", (ext,)).fetchone()
                conn.execute(
                    "UPDATE activities SET is_elevation_corrected = 1, corrected_gain_m = 55.0, elevation_provider = 'kartverket' WHERE id = ?",
                    (row["id"],),
                )
                tr = conn.execute("SELECT id, points_json FROM activity_tracks WHERE activity_id = ?", (row["id"],)).fetchone()
                pts = json.loads(tr["points_json"])
                for p in pts:
                    p["ele_corrected"] = 123.0
                conn.execute("UPDATE activity_tracks SET points_json = ? WHERE id = ?", (json.dumps(pts), tr["id"]))

        # Second sync must NOT re-fetch streams and must preserve ele_corrected
        asyncio.run(_run())
        assert stream_calls == ["strava", "intervals"]
        with db_mod.get_conn() as conn:
            for ext in ("strava_4242", "intervals_i777"):
                row = conn.execute("SELECT id, is_elevation_corrected FROM activities WHERE external_id = ?", (ext,)).fetchone()
                assert row["is_elevation_corrected"] == 1
                tr = conn.execute("SELECT points_json FROM activity_tracks WHERE activity_id = ?", (row["id"],)).fetchone()
                assert json.loads(tr["points_json"])[0]["ele_corrected"] == 123.0

            # Resetting corrections on update (e.g. when tracks arrive on retry) must still refresh summary metrics
            db_mod.upsert_activity(
                conn,
                external_id="strava_4242",
                source="strava",
                device_name="Strava",
                device_type="watch",
                name="Morning Trail",
                activity_type="run",
                start_time="2026-10-01T08:00:00+00:00",
                duration_sec=1800,
                distance_m=5000,
                avg_hr=158,
                max_hr=182,
                calories=540,
                avg_cadence=88.5,
                avg_power=265.0,
                has_gps=True,
                reset_corrections_on_update=True,
            )
            refreshed = conn.execute(
                "SELECT avg_hr, max_hr, calories, avg_cadence, avg_power, is_elevation_corrected, is_snapped "
                "FROM activities WHERE external_id = 'strava_4242'"
            ).fetchone()
            assert refreshed["avg_hr"] == 158
            assert refreshed["max_hr"] == 182
            assert refreshed["calories"] == 540
            assert abs(refreshed["avg_cadence"] - 88.5) < 1e-6
            assert abs(refreshed["avg_power"] - 265.0) < 1e-6
            assert refreshed["is_elevation_corrected"] == 0
            assert refreshed["is_snapped"] == 0


def test_a3_strava_resync_with_new_tracks_resets_correction_flags(make_app_client) -> None:
    """D3/A3: When a previously trackless Strava activity later gets streams on sync, correction flags reset."""
    client, db_mod = make_app_client()
    return_streams = False

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "strava.com/api/v3/athlete/activities" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9090,
                        "name": "Retry Streams Run",
                        "sport_type": "Run",
                        "start_date": "2026-10-02T08:00:00Z",
                        "elapsed_time": 1200,
                        "moving_time": 1150,
                        "distance": 4500.0,
                        "total_elevation_gain": 60.0,
                        "average_speed": 3.7,
                        "max_speed": 4.8,
                        "start_latlng": [60.0, 10.0],
                    }
                ],
            )
        if "strava.com/api/v3/activities/9090/streams" in url:
            if not return_streams:
                return httpx.Response(503, text="Temporary failure")
            return httpx.Response(
                200,
                json={
                    "latlng": {"data": [[60.0, 10.0], [60.005, 10.005]]},
                    "altitude": {"data": [100.0, 120.0]},
                    "time": {"data": [0, 300]},
                },
            )
        return httpx.Response(404)

    with client:
        from datetime import date
        from app.services.providers import _sync_strava

        async def _run_sync():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
                await _sync_strava(hc, "tok", date(2026, 9, 1))

        # First sync fails to fetch streams -> activity saved without tracks
        asyncio.run(_run_sync())
        with db_mod.get_conn() as conn:
            conn.execute(
                "UPDATE activities SET is_elevation_corrected = 1, is_snapped = 1, corrected_gain_m = 77.0 "
                "WHERE external_id = 'strava_9090'"
            )

        # Second sync succeeds with streams -> tracks inserted and stale correction flags reset to 0
        return_streams = True
        asyncio.run(_run_sync())
        with db_mod.get_conn() as conn:
            row = conn.execute(
                "SELECT id, has_gps, is_elevation_corrected, is_snapped, corrected_gain_m "
                "FROM activities WHERE external_id = 'strava_9090'"
            ).fetchone()
            assert row["has_gps"] == 1
            assert row["is_elevation_corrected"] == 0
            assert row["is_snapped"] == 0
            assert row["corrected_gain_m"] is None
            trk_cnt = conn.execute(
                "SELECT COUNT(*) FROM activity_tracks WHERE activity_id = ?", (row["id"],)
            ).fetchone()[0]
            assert trk_cnt == 1


def test_a5_send_to_garmin_transliterates_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A5: Nordic chars transliterate cleanly (Åsen -> Asen.gpx) and collisions get _2 suffix."""
    from app.services.garmin_device import write_gpx_to_garmin_device

    fake_usb = tmp_path / "USB"
    newfiles = fake_usb / "GARMIN" / "NewFiles"
    newfiles.mkdir(parents=True)
    monkeypatch.setenv("GARMIN_DEVICE_PATH", str(fake_usb))
    import app.config as cfg_mod

    importlib.reload(cfg_mod)

    with patch("app.services.garmin_device._candidate_mount_roots", return_value=[]):
        r1 = write_gpx_to_garmin_device(str(newfiles), "Åsen", "<gpx>1</gpx>")
        assert r1["filename"] == "Asen.gpx"

        r2 = write_gpx_to_garmin_device(str(newfiles), "Tur til Ål", "<gpx>2</gpx>")
        r3 = write_gpx_to_garmin_device(str(newfiles), "Tur til Øl", "<gpx>3</gpx>")
        assert r2["filename"] == "Tur_til_Al.gpx"
        assert r3["filename"] == "Tur_til_Ol.gpx"

        r4 = write_gpx_to_garmin_device(str(newfiles), "Åsen", "<gpx>4</gpx>")
        assert r4["filename"] == "Asen_2.gpx"
        assert (newfiles / "Asen.gpx").read_text(encoding="utf-8") == "<gpx>1</gpx>"
        assert (newfiles / "Asen_2.gpx").read_text(encoding="utf-8") == "<gpx>4</gpx>"


def test_a7_activities_pagination_offset_and_total_header(make_app_client) -> None:
    """A7: /api/activities supports offset pagination and exposes X-Total-Count."""
    client, db_mod = make_app_client()
    with client:
        with db_mod.get_conn() as conn:
            for i in range(5):
                db_mod.upsert_activity(
                    conn,
                    external_id=f"act_{i}",
                    source="manual_upload",
                    device_name="Watch",
                    device_type="watch",
                    name=f"Run {i}",
                    activity_type="running",
                    start_time=f"2026-10-0{i + 1}T08:00:00+00:00",
                )
        r1 = client.get("/api/activities?limit=2&offset=0")
        assert r1.status_code == 200
        assert r1.headers.get("X-Total-Count") == "5"
        assert len(r1.json()) == 2
        r2 = client.get("/api/activities?limit=2&offset=2")
        assert r2.status_code == 200
        assert len(r2.json()) == 2
        ids = {a["id"] for a in r1.json()} | {a["id"] for a in r2.json()}
        assert len(ids) == 4


def test_a8_segment_stats_matches_masked_indices_when_privacy_enabled(make_app_client) -> None:
    """A8: compute_segment_stats applies the same privacy mask as GET /api/activities/{id}."""
    client, db_mod = make_app_client()
    with client:
        client.post(
            "/api/settings/privacy",
            json={"enabled": True, "home_lat": 59.91, "home_lon": 10.75, "radius_m": 500.0},
        )
        pts = [
            {"lat": 59.9100, "lon": 10.7500, "ele_raw": 100.0},  # inside privacy zone
            {"lat": 59.9105, "lon": 10.7505, "ele_raw": 105.0},  # inside privacy zone
            {"lat": 59.9200, "lon": 10.7600, "ele_raw": 120.0},  # outside (masked idx 0)
            {"lat": 59.9300, "lon": 10.7700, "ele_raw": 150.0},  # outside (masked idx 1)
            {"lat": 59.9400, "lon": 10.7800, "ele_raw": 180.0},  # outside (masked idx 2)
        ]
        with db_mod.get_conn() as conn:
            act_id = db_mod.upsert_activity(
                conn,
                external_id="priv_seg",
                source="manual_upload",
                device_name="Watch",
                device_type="watch",
                name="Priv Run",
                activity_type="running",
                start_time="2026-10-01T08:00:00+00:00",
                has_gps=True,
            )
            db_mod.replace_own_activity_tracks(
                conn,
                act_id,
                [{"track_name": "Main", "track_role": "primary", "color": "#22c55e", "points": pts, "waypoints": [], "stats": {}}],
            )
        detail = client.get(f"/api/activities/{act_id}").json()
        masked_pts = detail["tracks"][0]["points"]
        assert len(masked_pts) == 3

        from app.services.geo import haversine_m

        expected_dist = round(
            haversine_m(masked_pts[0]["lat"], masked_pts[0]["lon"], masked_pts[1]["lat"], masked_pts[1]["lon"])
            + haversine_m(masked_pts[1]["lat"], masked_pts[1]["lon"], masked_pts[2]["lat"], masked_pts[2]["lon"]),
            1,
        )
        seg = client.post(
            f"/api/activities/{act_id}/segment-stats",
            json={"track_index": 0, "start_idx": 0, "end_idx": 2, "use_snapped": False},
        )
        assert seg.status_code == 200
        assert seg.json()["distance_m"] == expected_dist


def test_a9_folder_scan_preserves_tcx_fields_and_derives_source(make_app_client, tmp_path: Path) -> None:
    """A9: Folder scan keeps cadence/calories/metadata and uses manual_upload for non-Alpha files."""
    client, db_mod = make_app_client()
    alpha_dir = tmp_path / "alpha"
    alpha_dir.mkdir(parents=True, exist_ok=True)
    tcx = b"""<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities><Activity Sport="Running"><Id>2026-10-01T08:00:00Z</Id>
    <Lap StartTime="2026-10-01T08:00:00Z"><Calories>420</Calories><Track>
      <Trackpoint><Time>2026-10-01T08:00:00Z</Time><Position><LatitudeDegrees>60.0</LatitudeDegrees><LongitudeDegrees>10.0</LongitudeDegrees></Position><Cadence>86</Cadence></Trackpoint>
      <Trackpoint><Time>2026-10-01T08:05:00Z</Time><Position><LatitudeDegrees>60.01</LatitudeDegrees><LongitudeDegrees>10.01</LongitudeDegrees></Position><Cadence>88</Cadence></Trackpoint>
    </Track></Lap>
  </Activity></Activities>
</TrainingCenterDatabase>"""
    (alpha_dir / "polar_run.tcx").write_bytes(tcx)

    with client:
        resp = client.post("/api/settings/scan-alpha-folder")
        assert resp.status_code == 200
        with db_mod.get_conn() as conn:
            row = conn.execute("SELECT source, avg_cadence, calories FROM activities WHERE external_id = 'folder_polar_run.tcx'").fetchone()
            assert row is not None
            assert row["source"] == "manual_upload"
            assert row["avg_cadence"] == 87.0
            assert row["calories"] == 420
