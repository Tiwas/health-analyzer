from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


def test_c1_tests_never_touch_repo_env_or_paths_outside_tmp_path(make_app_client, tmp_path: Path):
    import app.db as db_mod

    touched: list[Path] = []

    def guard_restrict(path: Path, *, is_dir: bool = False) -> None:
        resolved = Path(path).resolve()
        touched.append(resolved)
        assert resolved.is_relative_to(tmp_path.resolve()), (
            f"Test attempted to modify permissions outside tmp_path: {resolved}"
        )

    client, reloaded_db = make_app_client()
    with patch.object(reloaded_db, "_restrict_path_permissions", side_effect=guard_restrict):
        with client:
            assert client.get("/api/ping").status_code == 200
        assert len(touched) >= 1
    assert db_mod.BASE_DIR.resolve().is_relative_to(tmp_path.resolve())


@pytest.mark.anyio
async def test_c3_c4_garmin_key_code_deduplicated_and_invalid_data_mode_uses_domain_error(make_app_client):
    client, _ = make_app_client()
    with client:
        from app.errors import DomainError
        from app.services.garmin_api import GarminPersonalApiService
        from app.services.sample_data import set_data_mode

        svc = GarminPersonalApiService(api_key="")
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as hc:
            with pytest.raises(DomainError) as exc1:
                await svc.obtain_bearer_token(hc)
            assert exc1.value.code == "GARMIN_KEY_NOT_CONFIGURED"

        with pytest.raises(DomainError) as exc2:
            await svc.sync_recent_data(days_back=1)
        assert exc2.value.code == "GARMIN_KEY_NOT_CONFIGURED"

        with pytest.raises(DomainError) as exc3:
            set_data_mode("bogus")
        assert exc3.value.code == "INVALID_DATA_MODE"
        assert exc3.value.status_code == 400
        assert exc3.value.params["mode"] == "bogus"

    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    assert "GARMIN_API_KEY_MISSING" not in en_text
    assert "GARMIN_API_KEY_MISSING" not in nb_text
    assert "INVALID_DATA_MODE:" in en_text
    assert "INVALID_DATA_MODE:" in nb_text

    contributing = (repo_root / "CONTRIBUTING.md").read_text(encoding="utf-8")
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "APP_NAME=${APP_NAME:-Health Analyzer}" in compose
    assert "to konfigurasjonsvariabler" not in contributing
