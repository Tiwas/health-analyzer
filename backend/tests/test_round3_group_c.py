import importlib
import json
import os
import subprocess
import tracemalloc
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, object]:
    db_file = tmp_path / "test_r3_c.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("SEED_DEMO_DATA", "false")
    monkeypatch.setenv("ALPHA_IMPORT_DIR", str(tmp_path / "alpha"))
    monkeypatch.setenv("FRONTEND_PORT_FILE_PATH", str(tmp_path / ".frontend_port"))
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("CORS_ORIGINS", raising=False)

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), db_mod


def test_c1_storage_acl_protects_data_dir_and_env_file_on_windows_and_posix(tmp_path: Path):
    import app.db as db_mod

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "secret.db"
    env_file = tmp_path / ".env"
    env_file.write_text("GARMIN_PERSONAL_API_KEY=secret\n", encoding="utf-8")

    # 1) Windows: icacls invoked for db file, data dir (with OI/CI), and .env
    invoked: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        invoked.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch.object(os, "name", "nt"),
        patch("app.db.subprocess.run", side_effect=fake_run),
        patch("app.db.BASE_DIR", tmp_path),
    ):
        db_mod.init_db(db_file)

    assert any(cmd[0].lower() == "icacls" and str(db_file) in cmd for cmd in invoked)
    assert any(
        cmd[0].lower() == "icacls" and str(data_dir) in cmd and any("(OI)(CI)F" in arg for arg in cmd)
        for cmd in invoked
    )
    assert any(cmd[0].lower() == "icacls" and str(env_file) in cmd for cmd in invoked)

    # 2) POSIX: chmod 0o700 on data dir and 0o600 on db file & .env
    chmods: list[tuple[str, int]] = []

    def fake_chmod(path, mode):
        chmods.append((str(path), mode))

    with (
        patch.object(os, "name", "posix"),
        patch("app.db.os.chmod", side_effect=fake_chmod),
        patch("app.db.BASE_DIR", tmp_path),
    ):
        db_mod.init_db(db_file)

    assert (str(data_dir), 0o700) in chmods
    assert (str(db_file), 0o600) in chmods
    assert (str(env_file), 0o600) in chmods


def test_c2_activity_detail_omits_raw_metadata_and_location_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    client, db_mod = _make_client(tmp_path, monkeypatch)
    with client:
        with db_mod.get_conn() as conn:
            act_id = db_mod.upsert_activity(
                conn,
                external_id="c2_meta",
                source="strava",
                device_name="Strava",
                device_type="watch",
                name="Meta Test",
                activity_type="running",
                start_time="2026-10-01T08:00:00+00:00",
                duration_sec=1800,
                distance_m=5000,
                has_gps=False,
                raw_metadata={
                    "position_long": 10.123456,
                    "nec_long": 10.223456,
                    "start_point": [60.123, 10.123],
                    "STARTLAT": 60.123456,
                    "activityName": "Meta Test",
                },
            )

        # Both with privacy disabled and enabled, none of the raw_metadata location keys leak
        for enabled in (False, True):
            client.post(
                "/api/settings/privacy",
                json={"enabled": enabled, "home_lat": 60.0, "home_lon": 10.0, "radius_m": 300.0},
            )
            r = client.get(f"/api/activities/{act_id}")
            assert r.status_code == 200
            body = r.json()
            assert "raw_metadata" not in body
            text = json.dumps(body)
            for forbidden in ("position_long", "nec_long", "start_point", "STARTLAT"):
                assert forbidden not in text


def test_c3_framing_protection_headers_on_backend_and_vite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        r = client.get("/api/ping")
        assert r.status_code == 200
        assert r.headers.get("x-frame-options") == "DENY"
        assert "frame-ancestors 'none'" in (r.headers.get("content-security-policy") or "")

    repo_root = Path(__file__).resolve().parents[2]
    vite_cfg = (repo_root / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    assert "X-Frame-Options" in vite_cfg
    assert "frame-ancestors 'none'" in vite_cfg


def test_c4_xml_streaming_clears_non_track_elements_with_low_peak_memory():
    from app.services.parsers import parse_kml_bytes, parse_tcx_bytes

    # Build a KML with 120,000 stray non-Placemark elements + one valid track Placemark
    # Without clearing stray elements, storing 120k Element objects consumes > 25 MB; with clearing, < 10 MB.
    filler = "<ExtendedData><Data name='k'><value>v</value></Data></ExtendedData>" * 40_000
    kml_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
        + filler
        + '<Placemark><name>Track</name><LineString><coordinates>'
        '10.0,60.0,100 10.01,60.01,110'
        '</coordinates></LineString></Placemark>'
        '</Document></kml>'
    ).encode("utf-8")

    tracemalloc.start()
    try:
        parsed_kml = parse_kml_bytes(kml_bytes, "streaming.kml")
        _, peak_kml = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(parsed_kml["tracks"]) == 1
    assert len(parsed_kml["tracks"][0]["points"]) == 2
    assert peak_kml < 20 * 1024 * 1024, f"KML streaming peak too high: {peak_kml / (1024 * 1024):.1f} MB"

    # Build a TCX with 120,000 stray non-Trackpoint elements + two valid Trackpoints
    tcx_filler = "<Extensions><Note><Tag>x</Tag></Note></Extensions>" * 40_000
    tcx_bytes = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<TrainingCenterDatabase><Activities><Activity Sport="Running"><Lap>'
        + tcx_filler
        + '<Track>'
        '<Trackpoint><Time>2026-10-01T08:00:00Z</Time>'
        '<Position><LatitudeDegrees>60.0</LatitudeDegrees><LongitudeDegrees>10.0</LongitudeDegrees></Position>'
        '<AltitudeMeters>100</AltitudeMeters></Trackpoint>'
        '<Trackpoint><Time>2026-10-01T08:01:00Z</Time>'
        '<Position><LatitudeDegrees>60.01</LatitudeDegrees><LongitudeDegrees>10.01</LongitudeDegrees></Position>'
        '<AltitudeMeters>110</AltitudeMeters></Trackpoint>'
        '</Track></Lap></Activity></Activities></TrainingCenterDatabase>'
    ).encode("utf-8")

    tracemalloc.start()
    try:
        parsed_tcx = parse_tcx_bytes(tcx_bytes, "streaming.tcx")
        _, peak_tcx = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(parsed_tcx["tracks"]) == 1
    assert len(parsed_tcx["tracks"][0]["points"]) == 2
    assert peak_tcx < 20 * 1024 * 1024, f"TCX streaming peak too high: {peak_tcx / (1024 * 1024):.1f} MB"
