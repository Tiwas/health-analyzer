from __future__ import annotations

from unittest.mock import AsyncMock, patch


def test_b2_sync_all_collects_and_returns_warnings_from_sources(make_app_client):
    client, db_mod = make_app_client()
    with client:
        client.post("/api/settings/api-key", json={"api_key": "fake-key-1234", "clear_demo": False})
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token, refresh_token, expires_at)
                VALUES ('oura', 'oauth2', 'cid', 'csec', 'tok', 'rtok', '2099-01-01T00:00:00+00:00')
                """
            )

        garmin_warn = {
            "code": "AUTO_SWITCHED_TO_PERSONAL_MODE",
            "params": {},
            "message": "Switched to personal data mode.",
        }
        oura_warn = {
            "code": "OURA_ENDPOINT_ERROR",
            "params": {"endpoint": "daily_sleep", "reason": "TimeoutException"},
            "message": "Oura daily_sleep failed.",
        }

        with (
            patch(
                "app.services.auto_sync.GarminPersonalApiService.sync_recent_data",
                new=AsyncMock(
                    return_value={
                        "activities_synced": 1,
                        "health_days_synced": 0,
                        "sleep_days_synced": 0,
                        "errors": [],
                        "warnings": [garmin_warn],
                    }
                ),
            ),
            patch(
                "app.services.auto_sync.sync_provider",
                new=AsyncMock(
                    return_value={
                        "sleep_days": 1,
                        "errors": [],
                        "warnings": [oura_warn],
                    }
                ),
            ),
        ):
            r = client.post("/api/settings/sync-all", json={"days_back": 7, "include_fit_files": False})

        assert r.status_code == 200
        body = r.json()
        assert "warnings" in body
        codes = [w["code"] for w in body["warnings"]]
        assert codes == ["AUTO_SWITCHED_TO_PERSONAL_MODE", "OURA_ENDPOINT_ERROR"]
