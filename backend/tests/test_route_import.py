from __future__ import annotations

import importlib
import io
import os
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient


def _make_client(tmp_path: Path) -> TestClient:
    db_file = tmp_path / "test_route_import.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost")


def test_import_gpx_route_builds_editable_anchors_and_segments(tmp_path: Path) -> None:
    gpx = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Test">
  <trk><name>Skogstur</name><trkseg>
    <trkpt lat="60.0000" lon="10.0000"><ele>100</ele></trkpt>
    <trkpt lat="60.0010" lon="10.0020"><ele>120</ele></trkpt>
    <trkpt lat="60.0020" lon="10.0000"><ele>140</ele></trkpt>
    <trkpt lat="60.0030" lon="10.0030"><ele>130</ele></trkpt>
  </trkseg></trk>
</gpx>"""
    with _make_client(tmp_path) as client:
        resp = client.post(
            "/api/routes/import",
            files={"file": ("skogstur.gpx", gpx, "application/gpx+xml")},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "Skogstur"
        assert len(data["anchors"]) == 4
        assert len(data["segments"]) == 3
        assert data["distance_m"] > 0
        assert data["elevation_gain_m"] == 40.0
        assert data["elevation_loss_m"] == 10.0
        assert len(data["elevation_profile"]) == 4
        assert all(s["mode"] == "freehand" for s in data["segments"])


def test_import_kml_and_kmz_simplifies_large_track_into_bounded_anchors(tmp_path: Path) -> None:
    # Build a 120-point zig-zag KML track inside a KMZ archive
    coords = " ".join(
        f"{10.0 + i * 0.001:.5f},{60.0 + (0.0008 if i % 7 == 0 else 0.0):.5f},{200 + i}"
        for i in range(120)
    )
    kml = f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document><Placemark><name>Lang Rygg</name><LineString><coordinates>{coords}</coordinates></LineString></Placemark></Document>
</kml>""".encode("utf-8")

    kmz_buf = io.BytesIO()
    with zipfile.ZipFile(kmz_buf, "w") as zf:
        zf.writestr("doc.kml", kml)

    with _make_client(tmp_path) as client:
        r_kml = client.post("/api/routes/import", files={"file": ("rygg.kml", kml, "application/vnd.google-earth.kml+xml")})
        assert r_kml.status_code == 200
        d_kml = r_kml.json()
        assert 2 <= len(d_kml["anchors"]) <= 28
        assert len(d_kml["segments"]) == len(d_kml["anchors"]) - 1
        assert d_kml["total_points"] == 120
        assert len(d_kml["coordinates"]) == 120

        r_kmz = client.post("/api/routes/import", files={"file": ("rygg.kmz", kmz_buf.getvalue(), "application/vnd.google-earth.kmz")})
        assert r_kmz.status_code == 200
        d_kmz = r_kmz.json()
        assert len(d_kmz["anchors"]) == len(d_kml["anchors"])


def test_import_route_rejects_unsupported_extension_and_empty_track(tmp_path: Path) -> None:
    empty_gpx = b"""<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1"></gpx>"""
    with _make_client(tmp_path) as client:
        bad_ext = client.post("/api/routes/import", files={"file": ("notes.txt", b"hello", "text/plain")})
        assert bad_ext.status_code == 400
        assert bad_ext.json()["detail"]["code"] == "UNSUPPORTED_ROUTE_FORMAT"

        no_pts = client.post("/api/routes/import", files={"file": ("empty.gpx", empty_gpx, "application/gpx+xml")})
        assert no_pts.status_code == 400
        assert no_pts.json()["detail"]["code"] == "ROUTE_NO_POINTS"


def test_garmin_usb_device_discovery_and_send_route(tmp_path: Path) -> None:
    fake_usb = tmp_path / "GARMIN_USB"
    garmin_dir = fake_usb / "GARMIN"
    newfiles = garmin_dir / "NewFiles"
    newfiles.mkdir(parents=True)
    (garmin_dir / "GarminDevice.xml").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<Device xmlns="http://www.garmin.com/xmlschemas/GarminDevice/v2">
  <Model><Description>Garmin Fenix 8</Description></Model>
</Device>""",
        encoding="utf-8",
    )

    os.environ["GARMIN_DEVICE_PATH"] = str(fake_usb)
    try:
        from unittest.mock import patch

        with patch("app.services.garmin_device._candidate_mount_roots", return_value=[]):
            with _make_client(tmp_path) as client:
                dev_resp = client.get("/api/routes/garmin-devices")
                assert dev_resp.status_code == 200
                payload = dev_resp.json()
                assert payload["garmin_connect_courses_url"].startswith("https://connect.garmin.com/")
                matched = [d for d in payload["devices"] if d["name"] == "Garmin Fenix 8"]
                assert len(matched) == 1
                target_dir = matched[0]["target_dir"]

                route_body = {
                    "name": "Ødemørk Eventyrstien",
                    "description": "Test",
                    "activity_profile": "trail",
                    "anchors": [
                        {"id": "a1", "lat": 59.61, "lon": 10.75, "label": "Start"},
                        {"id": "a2", "lat": 59.62, "lon": 10.76, "label": "Slutt"},
                    ],
                    "segments": [],
                    "coordinates": [[10.75, 59.61, 120], [10.76, 59.62, 145]],
                    "distance_m": 1250.0,
                    "elevation_gain_m": 25.0,
                    "elevation_loss_m": 0.0,
                    "estimated_duration_sec": 900.0,
                }

                send_resp = client.post(
                    "/api/routes/send-to-garmin",
                    json={"route": route_body, "target_dir": target_dir},
                )
                assert send_resp.status_code == 200
                sent = send_resp.json()
                assert sent["ok"] is True
                assert sent["device_name"] == "Garmin Fenix 8"
                written = Path(sent["file_path"])
                assert written.exists()
                gpx_text = written.read_text(encoding="utf-8")
                assert "<gpx" in gpx_text
                assert "59.61" in gpx_text

                # Reject arbitrary non-Garmin path (path traversal / allowlist protection)
                evil_dir = tmp_path / "not_garmin"
                evil_dir.mkdir()
                bad_resp = client.post(
                    "/api/routes/send-to-garmin",
                    json={"route": route_body, "target_dir": str(evil_dir)},
                )
                assert bad_resp.status_code == 404
                assert bad_resp.json()["detail"]["code"] == "GARMIN_DEVICE_NOT_FOUND"
    finally:
        os.environ.pop("GARMIN_DEVICE_PATH", None)
