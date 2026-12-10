from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

_ISOLATED_ENV_KEYS = (
    "DATABASE_URL",
    "SEED_DEMO_DATA",
    "ALPHA_IMPORT_DIR",
    "ALPHA_DOG_NAMES",
    "FRONTEND_PORT_FILE_PATH",
    "ALLOWED_HOSTS",
    "CORS_ORIGINS",
    "MAX_UPLOAD_MB",
    "MAX_UNZIPPED_MB",
    "MAX_XML_MB",
    "MAX_XML_ELEMENTS",
    "ENABLE_API_DOCS",
    "GARMIN_PERSONAL_API_KEY",
    "GARMIN_DEVICE_PATH",
    "PUBLIC_API_BASE_URL",
    "APP_NAME",
    "FRONTEND_URL",
    "DEV_RELOAD",
    "RUNNING_IN_DOCKER",
    "AUTO_SYNC_INTERVAL_HOURS",
)


async def _noop_auto_sync_loop() -> None:
    """Stub background auto-sync loop in tests so TestClient lifespan never triggers network calls."""
    return None


@pytest.fixture(autouse=True)
def _restore_environment_after_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Prevent any test from leaking environment mutations or touching the repo's real .env/data files."""
    import app.db as db_mod
    import app.main as main_mod
    import app.services.auto_sync as auto_sync_mod

    snapshot = dict(os.environ)
    monkeypatch.setattr(db_mod, "BASE_DIR", tmp_path)
    # Patch the source module too: test helpers that importlib.reload(app.main) re-import auto_sync_loop from it.
    monkeypatch.setattr(auto_sync_mod, "auto_sync_loop", _noop_auto_sync_loop)
    monkeypatch.setattr(main_mod, "auto_sync_loop", _noop_auto_sync_loop)
    auto_sync_mod.reset_auto_sync_loop_state()
    monkeypatch.setenv("FRONTEND_PORT_FILE_PATH", str(tmp_path / ".frontend_port"))
    for key in (
        "MAX_UPLOAD_MB",
        "MAX_UNZIPPED_MB",
        "MAX_XML_MB",
        "MAX_XML_ELEMENTS",
        "ENABLE_API_DOCS",
        "ALLOWED_HOSTS",
        "CORS_ORIGINS",
        "GARMIN_PERSONAL_API_KEY",
        "GARMIN_DEVICE_PATH",
        "PUBLIC_API_BASE_URL",
        "ALPHA_DOG_NAMES",
        "DEV_RELOAD",
        "AUTO_SYNC_INTERVAL_HOURS",
    ):
        monkeypatch.delenv(key, raising=False)
    try:
        yield
    finally:
        # Clean up any direct os.environ mutations performed by legacy tests
        for key in list(os.environ.keys()):
            if key not in snapshot:
                os.environ.pop(key, None)
        for key, val in snapshot.items():
            if os.environ.get(key) != val:
                os.environ[key] = val


@pytest.fixture
def make_app_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[TestClient, Any]]:
    """Shared isolated TestClient factory using monkeypatch so no env state leaks across tests."""
    counter = 0

    def _factory(
        *,
        seed_demo: bool = False,
        db_name: str | None = None,
        max_upload_mb: int | None = None,
        max_unzipped_mb: int | None = None,
        max_xml_mb: int | None = None,
        max_xml_elements: int | None = None,
        enable_api_docs: bool | None = None,
        extra_env: dict[str, str | None] | None = None,
    ) -> tuple[TestClient, Any]:
        nonlocal counter
        counter += 1
        fname = db_name or (f"test_{counter}.db" if counter > 1 else "test.db")
        db_file = tmp_path / fname

        for key in _ISOLATED_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)

        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
        monkeypatch.setenv("SEED_DEMO_DATA", "true" if seed_demo else "false")
        monkeypatch.setenv("ALPHA_IMPORT_DIR", str(tmp_path / "alpha"))
        monkeypatch.setenv("FRONTEND_PORT_FILE_PATH", str(tmp_path / ".frontend_port"))

        if max_upload_mb is not None:
            monkeypatch.setenv("MAX_UPLOAD_MB", str(max_upload_mb))
        if max_unzipped_mb is not None:
            monkeypatch.setenv("MAX_UNZIPPED_MB", str(max_unzipped_mb))
        if max_xml_mb is not None:
            monkeypatch.setenv("MAX_XML_MB", str(max_xml_mb))
        if max_xml_elements is not None:
            monkeypatch.setenv("MAX_XML_ELEMENTS", str(max_xml_elements))
        if enable_api_docs is not None:
            monkeypatch.setenv("ENABLE_API_DOCS", "true" if enable_api_docs else "false")
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    monkeypatch.delenv(k, raising=False)
                else:
                    monkeypatch.setenv(k, v)

        import app.config as cfg_mod
        import app.db as db_mod
        import app.main as main_mod

        importlib.reload(cfg_mod)
        importlib.reload(db_mod)
        monkeypatch.setattr(db_mod, "BASE_DIR", tmp_path)
        importlib.reload(main_mod)
        monkeypatch.setattr(main_mod, "auto_sync_loop", _noop_auto_sync_loop)
        return TestClient(main_mod.app, base_url="http://localhost"), db_mod

    return _factory
