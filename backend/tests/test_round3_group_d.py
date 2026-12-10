from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


def test_d4_startup_migrations_record_markers_and_skip_on_second_init(make_app_client):
    client, db_mod = make_app_client()
    with client:
        with db_mod.get_conn() as conn:
            markers = {
                r["key"]: r["value"]
                for r in conn.execute(
                    "SELECT key, value FROM app_settings WHERE key LIKE 'migration_%'"
                ).fetchall()
            }
        assert markers.get("migration_demo_routes_v1") == "1"
        assert markers.get("migration_step_goal_null_v1") == "1"
        assert markers.get("migration_withings_steps_null_v1") == "1"
        assert markers.get("migration_activity_utc_v1") == "1"

        # Insert a non-UTC row and a withings row with steps=0; second init_db must NOT re-run one-time migrations
        with db_mod.get_conn() as conn:
            conn.execute(
                """
                INSERT INTO activities (external_id, source, name, start_time, raw_metadata_json)
                VALUES ('after_marker', 'manual_upload', 'After Marker', '2026-07-01T12:00:00+02:00', '{}')
                """
            )
            conn.execute(
                """
                INSERT INTO daily_health (date, source, steps, step_goal)
                VALUES ('2026-07-01', 'withings', 0, 10000)
                """
            )
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            act_row = conn.execute(
                "SELECT start_time FROM activities WHERE external_id = 'after_marker'"
            ).fetchone()
            w_row = conn.execute(
                "SELECT steps FROM daily_health WHERE date = '2026-07-01' AND source = 'withings'"
            ).fetchone()
        assert act_row["start_time"] == "2026-07-01T12:00:00+02:00"
        assert w_row["steps"] == 0


@pytest.mark.anyio
async def test_d5_garmin_pagination_cap_stops_loop_and_emits_structured_warning(make_app_client):
    client, _ = make_app_client()
    with client:
        import app.services.garmin_api as garmin_mod

        assert hasattr(garmin_mod, "MAX_ACTIVITY_PAGES")
        assert garmin_mod.MAX_ACTIVITY_PAGES == 100

        svc = garmin_mod.GarminPersonalApiService(api_key="fake-key")
        svc._bearer_token = "tok"
        svc._token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

        page_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal page_calls
            if "/activitylist-service/activities/search/activities" in str(request.url):
                page_calls += 1
                # Return a full page of 100 activities every time so cap triggers
                start_idx = int(request.url.params.get("start", "0"))
                return httpx.Response(
                    200,
                    json=[
                        {
                            "activityId": start_idx + i + 1,
                            "activityName": f"Run {start_idx + i + 1}",
                            "activityType": {"typeKey": "running"},
                            "startTimeGMT": "2026-10-01 08:00:00",
                            "duration": 600,
                            "distance": 2000,
                        }
                        for i in range(100)
                    ],
                )
            return httpx.Response(204)

        orig_async_client = httpx.AsyncClient

        def fake_async_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return orig_async_client(*args, **kwargs)

        with (
            patch.object(garmin_mod, "MAX_ACTIVITY_PAGES", 2),
            patch("app.services.garmin_api.httpx.AsyncClient", side_effect=fake_async_client),
        ):
            summary = await svc.sync_recent_data(days_back=2, include_fit_files=False)

        assert page_calls == 2
        assert summary["activities_synced"] == 200
        assert any(
            isinstance(w, dict)
            and w.get("code") == "GARMIN_PAGE_CAP_REACHED"
            and (w.get("params") or {}).get("pages") == 2
            for w in summary.get("warnings", [])
        )

    repo_root = Path(__file__).resolve().parents[2]
    en_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "en.ts").read_text(encoding="utf-8")
    nb_text = (repo_root / "frontend" / "src" / "i18n" / "locales" / "nb.ts").read_text(encoding="utf-8")
    assert "GARMIN_PAGE_CAP_REACHED:" in en_text
    assert "GARMIN_PAGE_CAP_REACHED:" in nb_text
