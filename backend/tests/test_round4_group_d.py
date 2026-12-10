from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from fastapi.testclient import TestClient


def test_d1_security_headers_on_normal_400_trusted_host_and_500_unhandled_error(make_app_client):
    client, _ = make_app_client()
    app = client.app

    @app.get("/api/_test_boom_d1")
    def _boom():
        raise RuntimeError("forced failure for header test")

    expected = {
        "x-frame-options": "DENY",
        "content-security-policy": "frame-ancestors 'none'",
        "x-content-type-options": "nosniff",
        "referrer-policy": "no-referrer",
    }

    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as c:
        r_ok = c.get("/api/ping")
        assert r_ok.status_code == 200
        for h, val in expected.items():
            assert r_ok.headers.get(h) == val, f"200 missing {h}"

        r_400 = c.get("/api/ping", headers={"Host": "evil.example"})
        assert r_400.status_code == 400
        for h, val in expected.items():
            assert r_400.headers.get(h) == val, f"400 missing {h}"

        r_500 = c.get("/api/_test_boom_d1")
        assert r_500.status_code == 500
        for h, val in expected.items():
            assert r_500.headers.get(h) == val, f"500 missing {h}"

    repo_root = Path(__file__).resolve().parents[2]
    vite_cfg = (repo_root / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    assert "X-Content-Type-Options" in vite_cfg
    assert "nosniff" in vite_cfg
    assert "Referrer-Policy" in vite_cfg
    assert "no-referrer" in vite_cfg


def test_d2_external_db_path_does_not_chmod_parent_dir_and_uses_absolute_icacls(tmp_path: Path):
    import app.db as db_mod

    external_dir = tmp_path / "external_docs"
    external_dir.mkdir(parents=True, exist_ok=True)
    db_file = external_dir / "garmin.db"

    dir_calls: list[Path] = []
    file_calls: list[Path] = []

    def fake_restrict(path: Path, *, is_dir: bool = False) -> None:
        if is_dir:
            dir_calls.append(Path(path).resolve())
        else:
            file_calls.append(Path(path).resolve())

    with (
        patch("app.db.BASE_DIR", tmp_path),
        patch("app.db._restrict_path_permissions", side_effect=fake_restrict),
    ):
        db_mod.init_db(db_file)

    assert external_dir.resolve() not in dir_calls
    assert db_file.resolve() in file_calls

    # Verify Windows ACL uses absolute System32\icacls.exe path
    invoked: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        invoked.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch.object(os, "name", "nt"),
        patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=False),
        patch("app.db.subprocess.run", side_effect=fake_run),
        patch("app.db.BASE_DIR", tmp_path),
    ):
        db_mod._restrict_path_permissions(db_file, is_dir=False)

    assert len(invoked) == 1
    assert invoked[0][0].lower().endswith(r"\system32\icacls.exe")
    assert Path(invoked[0][0]).is_absolute()


def test_d3_gpx_filename_strips_cc_cf_caps_length_and_route_name_max_length(make_app_client):
    from app.services.garmin_device import build_gpx_content_disposition

    tricky_name = "Tur\u202e\u200b\x07_" + ("å" * 500)
    header = build_gpx_content_disposition(tricky_name)
    assert "filename*=UTF-8''" in header
    encoded_part = header.split("filename*=UTF-8''", 1)[1]
    decoded = unquote(encoded_part)
    assert "\u202e" not in decoded
    assert "\u200b" not in decoded
    assert "\x07" not in decoded
    assert "%E2%80%AE" not in header.upper()
    assert decoded.endswith(".gpx")
    assert len(decoded) <= 100

    client, _ = make_app_client()
    with client:
        r = client.post(
            "/api/routes",
            json={
                "name": "A" * 300,
                "description": "",
                "activity_profile": "trail",
                "anchors": [
                    {"id": "a1", "lat": 59.91, "lon": 10.75},
                    {"id": "a2", "lat": 59.92, "lon": 10.76},
                ],
                "segments": [],
                "coordinates": [[10.75, 59.91, 100], [10.76, 59.92, 120]],
            },
        )
        assert r.status_code == 422
