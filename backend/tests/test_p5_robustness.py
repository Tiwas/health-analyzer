import asyncio
import importlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


def _make_client(tmp_path: Path, *, seed_demo: bool = False) -> tuple[TestClient, object]:
    db_file = tmp_path / "test_p5.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "true" if seed_demo else "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")
    os.environ.pop("DEV_RELOAD", None)

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), db_mod


def test_days_back_bounds_and_concurrent_sync_lock_returns_409(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        assert client.post("/api/settings/sync", json={"days_back": 0}).status_code == 422
        assert client.post("/api/settings/sync", json={"days_back": 3651}).status_code == 422

        # Simulate an already-acquired per-provider lock for 'oura'
        import app.routers.providers as prov_router

        assert hasattr(prov_router, "_get_sync_lock")
        lock = prov_router._get_sync_lock("oura")

        async def _call_while_locked():
            async with lock:
                import httpx
                transport = httpx.ASGITransport(app=client.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as ac:
                    return await ac.post("/api/providers/oura/sync?days_back=7")

        resp = asyncio.run(_call_while_locked())
        assert resp.status_code == 409


def test_correct_activity_is_atomic_across_multiple_tracks(tmp_path: Path):
    client, db_mod = _make_client(tmp_path)
    with client:
        # Two-track GPX
        gpx = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Garmin Alpha">
  <trk><name>Handler</name><trkseg>
    <trkpt lat="60.0" lon="10.0"><ele>100.0</ele><time>2026-12-09T10:00:00Z</time></trkpt>
    <trkpt lat="60.01" lon="10.01"><ele>110.0</ele><time>2026-12-09T10:05:00Z</time></trkpt>
  </trkseg></trk>
  <trk><name>Dog 1</name><trkseg>
    <trkpt lat="60.001" lon="10.001"><ele>105.0</ele><time>2026-12-09T10:00:00Z</time></trkpt>
    <trkpt lat="60.012" lon="10.012"><ele>115.0</ele><time>2026-12-09T10:05:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""
        act_id = client.post("/api/activities/upload", files={"file": ("two.gpx", gpx.encode(), "application/gpx+xml")}).json()["id"]

        call_count = 0

        async def _fail_second_track(pts, skip_indices=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                updated = [dict(p, ele_corrected=777.0) for p in pts]
                return updated, 50.0, 0.0, "kartverket"
            raise RuntimeError("Simulated mid-correction failure")

        with patch("app.routers.activities.correct_track_elevations", side_effect=_fail_second_track):
            try:
                client.post(f"/api/activities/{act_id}/correct", json={"correct_elevation": True, "position_mode": "none"})
            except Exception:
                pass

        # Track 1 MUST NOT have persisted partial ele_corrected=777.0
        detail = client.get(f"/api/activities/{act_id}").json()
        assert detail["tracks"][0]["points"][0]["ele_corrected"] is None


def test_invalid_coordinates_return_422_instead_of_500(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        r_elev = client.post("/api/routes/elevation-profile", json={"coordinates": [[]]})
        assert r_elev.status_code == 422

        r_gpx = client.post(
            "/api/routes/export-preview-gpx",
            json={
                "name": "Bad",
                "anchors": [],
                "segments": [],
                "coordinates": [[]],
            },
        )
        assert r_gpx.status_code == 422


def test_clear_demo_preserves_user_route_with_same_name_as_demo(tmp_path: Path):
    client, db_mod = _make_client(tmp_path, seed_demo=True)
    with client:
        from app.services.sample_data import DEMO_ROUTE_NAME, clear_demo_data

        # User explicitly creates a planned route with the exact same name as the demo route
        created = client.post(
            "/api/routes",
            json={
                "name": DEMO_ROUTE_NAME,
                "description": "User own route",
                "activity_profile": "trail",
                "anchors": [{"id": "a1", "lat": 60.0, "lon": 10.0}, {"id": "a2", "lat": 60.01, "lon": 10.01}],
                "segments": [],
                "coordinates": [[10.0, 60.0], [10.01, 60.01]],
            },
        )
        assert created.status_code == 200
        user_route_id = created.json()["id"]

        res = clear_demo_data()
        assert res["routes_removed"] == 1
        routes = client.get("/api/routes").json()
        assert any(r["id"] == user_route_id for r in routes)


def test_dev_reload_defaults_false_in_run_py(tmp_path: Path):
    _make_client(tmp_path)
    import app.run as run_mod

    with (
        patch.object(run_mod, "BACKEND_PORT_FILE", tmp_path / "data" / ".backend_port"),
        patch.object(run_mod, "find_free_port", return_value=8009),
        patch.object(run_mod.uvicorn, "run") as mock_uv,
    ):
        run_mod.main()

    assert mock_uv.call_args.kwargs.get("reload") is False


def test_xml_entity_expansion_blocked_by_defusedxml(tmp_path: Path):
    client, _ = _make_client(tmp_path)
    with client:
        evil_kml = b"""<?xml version="1.0"?>
<!DOCTYPE foo [
  <!ENTITY lol "lol">
  <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">
]>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>&lol2;</name></Document></kml>"""
        resp = client.post(
            "/api/activities/upload",
            files={"file": ("evil.kml", evil_kml, "application/vnd.google-earth.kml+xml")},
        )
        assert resp.status_code == 400
