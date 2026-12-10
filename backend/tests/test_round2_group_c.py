import importlib
import io
import json
import os
import re
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

NORWEGIAN_LEAK_RE = re.compile(
    r"\b(mangler|overskrider|utpakket|størrelse|fant ingen|ikke støttet|støy|høyde korrigert|ukjent leverandør|ugyldig)\b",
    re.IGNORECASE,
)


def _make_client(tmp_path: Path, *, max_upload_mb: int = 1, max_unzipped_mb: int = 1) -> tuple[TestClient, object]:
    db_file = tmp_path / "test_r2_c.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")
    os.environ["MAX_UPLOAD_MB"] = str(max_upload_mb)
    os.environ["MAX_UNZIPPED_MB"] = str(max_unzipped_mb)
    os.environ.pop("ALLOWED_HOSTS", None)
    os.environ.pop("CORS_ORIGINS", None)

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), db_mod


def test_c1_correct_upload_and_folder_scan_return_structured_codes(tmp_path: Path):
    client, _ = _make_client(tmp_path, max_upload_mb=1)
    gpx_no_time = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1"><trk><name>Forest</name><trkseg>
  <trkpt lat="60.1" lon="10.1"><ele>100</ele></trkpt>
  <trkpt lat="60.102" lon="10.102"><ele>110</ele></trkpt>
  <trkpt lat="60.104" lon="10.104"><ele>120</ele></trkpt>
</trkseg></trk></gpx>"""

    with client:
        # 1) Upload without timestamps -> structured MISSING_START_TIME warning
        r_up = client.post(
            "/api/activities/upload",
            files={"file": ("notime.gpx", gpx_no_time, "application/gpx+xml")},
        )
        assert r_up.status_code == 200
        up_data = r_up.json()
        assert isinstance(up_data["warnings"][0], dict)
        assert up_data["warnings"][0]["code"] == "MISSING_START_TIME"
        assert not NORWEGIAN_LEAK_RE.search(json.dumps(up_data))

        # 2) /correct -> structured messages with codes, zero Norwegian text
        async def fake_elev(coords):
            return [150.0 + i * 5.0 for i in range(len(coords))], "kartverket"

        with patch("app.services.elevation.fetch_elevations_for_coords", side_effect=fake_elev):
            r_corr = client.post(
                f"/api/activities/{up_data['id']}/correct",
                json={"position_mode": "filter", "correct_elevation": True},
            )
            assert r_corr.status_code == 200
            corr_data = r_corr.json()
            assert len(corr_data["messages"]) >= 2
            assert all(isinstance(m, dict) and "code" in m for m in corr_data["messages"])
            codes = {m["code"] for m in corr_data["messages"]}
            assert "GPS_FILTERED" in codes
            assert "ELEVATION_CORRECTED" in codes
            assert not NORWEGIAN_LEAK_RE.search(json.dumps(corr_data))

        # 3) Folder scan -> structured warnings & errors
        alpha_dir = tmp_path / "alpha"
        alpha_dir.mkdir(parents=True, exist_ok=True)
        (alpha_dir / "scan_notime.gpx").write_bytes(gpx_no_time)
        (alpha_dir / "huge.gpx").write_bytes(b"x" * (1024 * 1024 + 100))

        r_scan = client.post("/api/settings/scan-alpha-folder")
        assert r_scan.status_code == 200
        scan_data = r_scan.json()
        assert any(isinstance(w, dict) and w["code"] == "MISSING_START_TIME" for w in scan_data["warnings"])
        assert any(isinstance(e, dict) and e["code"] == "SCAN_FILE_TOO_LARGE" for e in scan_data["errors"])
        assert not NORWEGIAN_LEAK_RE.search(json.dumps(scan_data))


def test_c2_parser_and_oauth_errors_use_dedicated_codes_without_norwegian(tmp_path: Path):
    client, _ = _make_client(tmp_path, max_upload_mb=5, max_unzipped_mb=1)
    with client:
        # 1) Unsupported file format -> UNSUPPORTED_FILE_FORMAT
        r_ext = client.post(
            "/api/activities/upload",
            files={"file": ("notes.txt", b"hello world", "text/plain")},
        )
        assert r_ext.status_code == 400
        d_ext = r_ext.json()["detail"]
        assert d_ext["code"] == "UNSUPPORTED_FILE_FORMAT"
        assert not NORWEGIAN_LEAK_RE.search(json.dumps(d_ext))

        # 2) KMZ without KML -> KMZ_NO_KML
        buf_empty = io.BytesIO()
        with zipfile.ZipFile(buf_empty, "w") as zf:
            zf.writestr("readme.txt", "no kml here")
        r_nokml = client.post(
            "/api/activities/upload",
            files={"file": ("empty.kmz", buf_empty.getvalue(), "application/vnd.google-earth.kmz")},
        )
        assert r_nokml.status_code == 400
        d_nokml = r_nokml.json()["detail"]
        assert d_nokml["code"] == "KMZ_NO_KML"
        assert not NORWEGIAN_LEAK_RE.search(json.dumps(d_nokml))

        # 3) Oversized KMZ -> ZIP_TOO_LARGE
        buf_big = io.BytesIO()
        big_kml = (
            '<?xml version="1.0" encoding="UTF-8"?><kml><Document>'
            + ("<name>" + ("A" * 1000) + "</name>") * 1200
            + "</Document></kml>"
        ).encode("utf-8")
        with zipfile.ZipFile(buf_big, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("doc.kml", big_kml)
        r_zip = client.post(
            "/api/activities/upload",
            files={"file": ("big.kmz", buf_big.getvalue(), "application/vnd.google-earth.kmz")},
        )
        assert r_zip.status_code == 400
        d_zip = r_zip.json()["detail"]
        assert d_zip["code"] == "ZIP_TOO_LARGE"
        assert not NORWEGIAN_LEAK_RE.search(json.dumps(d_zip))

        # 4) OAuth callback error redirects to allowed frontend_origin with ?oauth_error=
        client.post(
            "/api/providers/oura/credentials",
            json={"client_id": "cid", "client_secret": "csec"},
        )
        client.get("/api/providers/oura/authorize?frontend_origin=http://localhost:5173")
        r_cb = client.get(
            "/api/providers/oura/callback?error=access_denied",
            follow_redirects=False,
        )
        assert r_cb.status_code in (302, 307)
        assert "http://localhost:5173/?oauth_error=OAUTH_PROVIDER_ERROR" in r_cb.headers["location"]


def test_c1_c2_all_codes_present_in_en_and_nb_locales():
    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")

    required_codes = [
        "MISSING_START_TIME",
        "GPS_FILTERED",
        "DOG_TRACK_FILTERED",
        "SNAP_TOO_FEW_POINTS",
        "SNAP_UNAVAILABLE",
        "SNAP_NO_MATCH",
        "SNAP_SUCCESS",
        "SNAP_PRIVACY_ONLY",
        "ELEVATION_CORRECTED",
        "SCAN_FILE_TOO_LARGE",
        "SCAN_PARSE_ERROR",
        "FIT_DOWNLOAD_SKIPPED",
        "STRAVA_STREAMS_SKIPPED",
        "INTERVALS_STREAMS_SKIPPED",
        "ZIP_TOO_LARGE",
        "KMZ_NO_KML",
        "ZIP_NO_FIT",
        "UNSUPPORTED_FILE_FORMAT",
        "XML_TOO_MANY_ELEMENTS",
        "XML_TOO_LARGE",
        "XML_FORBIDDEN_CONSTRUCT",
        "DISALLOWED_ORIGIN",
        "OAUTH_PROVIDER_ERROR",
        "OAUTH_MISSING_CODE",
        "OAUTH_EXCHANGE_FAILED",
        "OAUTH_TOKEN_EXCHANGE_FAILED",
        "OURA_ENDPOINT_ERROR",
        "GARMIN_API_KEY_MISSING",
        "GARMIN_TOKEN_HTTP_ERROR",
        "GARMIN_TOKEN_EMPTY",
        "GARMIN_TOKEN_UNREADABLE",
        "AUTO_SWITCHED_TO_PERSONAL_MODE",
        "PERMISSION_DENIED",
        "POSITION_UNAVAILABLE",
        "TIMEOUT",
    ]
    for code in required_codes:
        assert f"{code}:" in en_text, f"Missing {code} in en.ts"
        assert f"{code}:" in nb_text, f"Missing {code} in nb.ts"
