import importlib
import json
import re
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

NORWEGIAN_LEAK_RE = re.compile(
    r"\b(mangler|feilet|tom respons|kunne ikke|ikke konfigurert|bruker estimert)\b",
    re.IGNORECASE,
)


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, object]:
    db_file = tmp_path / "test_r3_b.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("SEED_DEMO_DATA", "false")
    monkeypatch.setenv("ALPHA_IMPORT_DIR", str(tmp_path / "alpha"))
    monkeypatch.setenv("FRONTEND_PORT_FILE_PATH", str(tmp_path / ".frontend_port"))
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY", raising=False)
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("CORS_ORIGINS", raising=False)

    import app.config as cfg_mod
    import app.db as db_mod
    import app.main as main_mod

    importlib.reload(cfg_mod)
    importlib.reload(db_mod)
    importlib.reload(main_mod)
    return TestClient(main_mod.app, base_url="http://localhost"), db_mod


@pytest.mark.anyio
async def test_b1_oura_warnings_and_errors_are_structured_without_norwegian(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        from app.services.providers import _sync_oura

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/daily_readiness"):
                return httpx.Response(500, text="Oura upstream error")
            if path.endswith("/workout"):
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "w_notime",
                                "day": "2026-10-05",
                                "activity": "running",
                                "distance": 5000,
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"data": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            res = await _sync_oura(http_client, "tok", "2026-10-01", "2026-10-10")

        assert len(res["warnings"]) == 1
        assert isinstance(res["warnings"][0], dict)
        assert res["warnings"][0]["code"] == "MISSING_START_TIME"
        assert len(res["errors"]) == 1
        assert isinstance(res["errors"][0], dict)
        assert res["errors"][0]["code"] == "OURA_ENDPOINT_ERROR"
        assert res["errors"][0]["params"]["endpoint"] == "daily_readiness"
        assert not NORWEGIAN_LEAK_RE.search(json.dumps(res))


@pytest.mark.anyio
async def test_b2_garmin_token_errors_use_structured_domain_codes_without_body_or_norwegian(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    client, _ = _make_client(tmp_path, monkeypatch)
    with client:
        from app.errors import DomainError
        from app.services.garmin_api import GarminPersonalApiService

        # 1) Missing API key raises structured DomainError without Norwegian
        svc_empty = GarminPersonalApiService(api_key="")
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as hc:
            with pytest.raises(DomainError) as exc_empty:
                await svc_empty.obtain_bearer_token(hc)
            assert exc_empty.value.code == "GARMIN_API_KEY_MISSING"
            assert not NORWEGIAN_LEAK_RE.search(exc_empty.value.message)

        # 2) Token endpoint HTTP 500 -> returns GARMIN_TOKEN_HTTP_ERROR with status=500 and NO upstream body
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})

        def failing_transport(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="INTERNAL_GARMIN_SECRET_TRACEBACK_XYZ")

        orig_async_client = httpx.AsyncClient

        def fake_async_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(failing_transport)
            return orig_async_client(*args, **kwargs)

        with patch("app.services.garmin_api.httpx.AsyncClient", side_effect=fake_async_client):
            r = client.post("/api/settings/sync", json={"days_back": 7, "include_fit_files": False})

        assert r.status_code == 502
        detail = r.json()["detail"]
        assert detail["code"] == "GARMIN_TOKEN_HTTP_ERROR"
        assert detail["params"]["status"] == 500
        assert "INTERNAL_GARMIN_SECRET_TRACEBACK_XYZ" not in json.dumps(detail)
        assert not NORWEGIAN_LEAK_RE.search(json.dumps(detail))


def test_b1_b2_b5_b6_b8_locales_config_and_docs():
    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    for code in (
        "OURA_ENDPOINT_ERROR",
        "GARMIN_API_KEY_MISSING",
        "GARMIN_TOKEN_HTTP_ERROR",
        "GARMIN_TOKEN_EMPTY",
        "GARMIN_TOKEN_UNREADABLE",
    ):
        assert f"{code}:" in en_text, f"Missing {code} in en.ts"
        assert f"{code}:" in nb_text, f"Missing {code} in nb.ts"

    env_example = (repo_root / ".env.example").read_text(encoding="utf-8")
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    vite_cfg = (repo_root / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    app_cfg = (repo_root / "frontend" / "src" / "config" / "app.ts").read_text(encoding="utf-8")

    assert "FRONTEND_PORT_FILE_PATH" in env_example
    assert "RUNNING_IN_DOCKER" in env_example
    assert "FRONTEND_PORT_FILE_PATH" in readme
    assert "RUNNING_IN_DOCKER" in readme
    assert "FRONTEND_PORT_FILE_PATH" in vite_cfg
    assert "__APP_NAME__" in vite_cfg
    assert "__APP_NAME__" in app_cfg
    assert "Node.js 22+" in readme
    assert "min(MAX_UNZIPPED_MB, MAX_XML_MB)" in readme
