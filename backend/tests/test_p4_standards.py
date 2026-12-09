import asyncio
import importlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient


def _make_client(tmp_path: Path, *, app_name: str = "Custom Health App", frontend_url: str = "http://localhost:5199") -> TestClient:
    db_file = tmp_path / "test_p4.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ["SEED_DEMO_DATA"] = "false"
    os.environ["ALPHA_IMPORT_DIR"] = str(tmp_path / "alpha")
    os.environ["APP_NAME"] = app_name
    os.environ["FRONTEND_URL"] = frontend_url

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost")


def test_root_html_and_geocoding_use_central_app_name_and_frontend_url(tmp_path: Path):
    client = _make_client(tmp_path, app_name="MyApp <One>", frontend_url="http://localhost:5199")
    with client:
        import app.main as main_mod

        with patch.object(main_mod, "FRONTEND_DIST", tmp_path / "missing_dist"):
            res = client.get("/")
        assert res.status_code == 200
        assert "{settings.app_name}" not in res.text
        assert "MyApp &lt;One&gt; Backend" in res.text
        assert "http://localhost:5199" in res.text


def test_garmin_authenticator_runs_in_threadpool_without_mutating_os_environ(tmp_path: Path):
    _make_client(tmp_path)
    from app.services.garmin_api import GarminPersonalApiService

    svc = GarminPersonalApiService(api_key="GCDC_TEST", base_url="https://custom.garmin.example")
    prev_env = os.environ.get("GARMIN_PERSONAL_API_BASE_URL")
    os.environ.pop("GARMIN_PERSONAL_API_BASE_URL", None)

    class _FakeAuth:
        def __init__(self, **kwargs):
            self.base_url = "https://default.example"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def obtain_token(self, api_key: str):
            assert self.base_url == "https://custom.garmin.example"
            return SimpleNamespace(access_token="tok_xyz", expires_at=9999999999.0)

    import sys
    fake_mod = SimpleNamespace(PersonalApiAuthenticator=_FakeAuth)
    with patch.dict(sys.modules, {"garmin_personal_api": fake_mod}):
        tok = asyncio.run(svc.obtain_bearer_token(None))

    assert tok == "tok_xyz"
    assert "GARMIN_PERSONAL_API_BASE_URL" not in os.environ
    if prev_env is not None:
        os.environ["GARMIN_PERSONAL_API_BASE_URL"] = prev_env
