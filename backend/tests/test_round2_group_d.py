import importlib
import os
from pathlib import Path

from fastapi.testclient import TestClient


def test_d1_public_api_base_url_overrides_oauth_callback_url(tmp_path: Path):
    db_file = tmp_path / "test_d1.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALLOWED_HOSTS"] = "localhost,127.0.0.1,backend"
    os.environ["PUBLIC_API_BASE_URL"] = "http://localhost:8000"

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)

    try:
        client = TestClient(main_mod.app, base_url="http://backend:8000")
        with client:
            r = client.get("/api/providers", headers={"Host": "backend:8000"})
            assert r.status_code == 200
            oura = next(p for p in r.json() if p["provider"] == "oura")
            assert oura["redirect_uri"] == "http://localhost:8000/api/providers/oura/callback"
    finally:
        os.environ.pop("PUBLIC_API_BASE_URL", None)
        os.environ.pop("ALLOWED_HOSTS", None)


def test_d2_d3_dockerfiles_dockerignore_and_requirements_hardening():
    repo_root = Path(__file__).resolve().parents[2]

    fe_ignore = repo_root / "frontend" / ".dockerignore"
    be_ignore = repo_root / "backend" / ".dockerignore"
    assert fe_ignore.is_file()
    assert be_ignore.is_file()
    fe_ig_text = fe_ignore.read_text(encoding="utf-8")
    be_ig_text = be_ignore.read_text(encoding="utf-8")
    assert "node_modules" in fe_ig_text
    assert "dist" in fe_ig_text
    assert ".venv" in be_ig_text
    assert "__pycache__" in be_ig_text
    assert ".pytest_cache" in be_ig_text
    assert "data" in be_ig_text

    fe_df = (repo_root / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM node:22-alpine" in fe_df
    assert "npm ci" in fe_df
    assert "USER " in fe_df

    be_df = (repo_root / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER " in be_df

    req_runtime = (repo_root / "backend" / "requirements.txt").read_text(encoding="utf-8")
    req_dev = (repo_root / "backend" / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "pytest" not in req_runtime
    assert "pytest" in req_dev

    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    compose_lines = [line.strip() for line in compose.splitlines()]
    assert "PUBLIC_API_BASE_URL=http://localhost:8000" in compose
    assert any(line.endswith("ALLOWED_HOSTS=localhost,127.0.0.1") for line in compose_lines)
    assert "data-init:" in compose
    assert "chown -R ${APP_UID:-10001}:${APP_GID:-10001} /app/data" in compose


def test_d4_run_cleanup_removes_backend_port_file(tmp_path: Path):
    import app.run as run_mod

    port_file = tmp_path / ".backend_port"
    port_file.write_text("8001", encoding="utf-8")
    run_mod._cleanup_port_file(port_file)
    assert not port_file.exists()
