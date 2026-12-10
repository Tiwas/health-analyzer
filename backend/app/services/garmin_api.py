from __future__ import annotations

import base64
import json
import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
from starlette.concurrency import run_in_threadpool

from .. import config
from ..config import settings
from ..db import get_conn, replace_own_activity_tracks, upsert_activity
from ..errors import DomainError, structured_msg
from .numbers import (
    BP_DIASTOLIC_MAX,
    BP_DIASTOLIC_MIN,
    BP_SYSTOLIC_MAX,
    BP_SYSTOLIC_MIN,
    optional_float,
    parse_iso_date_prefix,
    strict_finite_number,
    validate_blood_pressure,
)
from .parsers import parse_fit_bytes
from .priority import detect_and_resolve_overlaps, normalize_utc_iso
from .sample_data import auto_switch_personal_notice, ensure_personal_mode_on_write

logger = logging.getLogger(__name__)

MAX_ACTIVITY_PAGES = 100


def _decode_jwt_exp(jwt_token: str) -> datetime:
    try:
        payload_b64 = jwt_token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
        if "exp" in payload:
            return datetime.fromtimestamp(float(payload["exp"]), tz=timezone.utc)
    except Exception:
        pass
    return datetime.now(timezone.utc) + timedelta(hours=23)


class GarminPersonalApiService:
    """Official Garmin Connect Personal API client with local SQLite synchronization."""

    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        self.api_key = (api_key if api_key is not None else self._load_effective_api_key()).strip()
        self.base_url = (base_url or settings.garmin_api_base_url).rstrip("/")
        self._bearer_token: str | None = None
        self._token_expires_at: datetime | None = None

    @staticmethod
    def _load_effective_api_key() -> str:
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'garmin_api_key'").fetchone()
            if row and row["value"]:
                return row["value"]
        return settings.garmin_personal_api_key

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def obtain_bearer_token(self, client: httpx.AsyncClient) -> str:
        if (
            self._bearer_token
            and self._token_expires_at
            and datetime.now(timezone.utc) < self._token_expires_at - timedelta(minutes=5)
        ):
            return self._bearer_token

        if not self.api_key:
            raise DomainError(
                "GARMIN_KEY_NOT_CONFIGURED",
                "Garmin Personal API key is not configured.",
                status_code=400,
            )

        # Use official garmin_personal_api package if available
        try:
            from garmin_personal_api import PersonalApiAuthenticator

            def _obtain_sync():
                with PersonalApiAuthenticator() as auth:
                    auth.base_url = self.base_url
                    return auth.obtain_token(self.api_key)

            token_data = await run_in_threadpool(_obtain_sync)
            self._bearer_token = token_data.access_token
            self._token_expires_at = datetime.fromtimestamp(token_data.expires_at, tz=timezone.utc)
            return self._bearer_token
        except ImportError:
            pass
        except Exception as exc:
            logger.warning("garmin_personal_api authenticator failed, falling back to direct HTTP: %s", exc)

        resp = await client.post(
            f"{self.base_url}/personalapitoken-service/personal-api/personal-api-key/token",
            headers={"Accept": "*/*", "Authorization": f"ApiKey {self.api_key}"},
            timeout=25.0,
        )
        if not resp.is_success:
            logger.warning("Garmin token endpoint returned HTTP %s: %s", resp.status_code, resp.text[:300])
            raise DomainError(
                "GARMIN_TOKEN_HTTP_ERROR",
                f"Garmin token endpoint returned HTTP {resp.status_code}.",
                status_code=502,
                status=resp.status_code,
            )

        raw_text = resp.text.strip()
        if not raw_text:
            raise DomainError(
                "GARMIN_TOKEN_EMPTY",
                "Empty response from Garmin token endpoint.",
                status_code=502,
            )

        # Garmin Personal API returns a raw JWT string (not JSON), but accept JSON too just in case.
        token = raw_text
        if raw_text.startswith("{"):
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                logger.warning("Garmin token endpoint returned malformed JSON: %s", exc)
                raise DomainError(
                    "GARMIN_TOKEN_UNREADABLE",
                    "Could not read Bearer token from Garmin Personal API.",
                    status_code=502,
                ) from exc
            token = payload.get("access_token") or payload.get("token") or payload.get("jwt") or ""
        if not token:
            raise DomainError(
                "GARMIN_TOKEN_UNREADABLE",
                "Could not read Bearer token from Garmin Personal API.",
                status_code=502,
            )

        self._bearer_token = token
        self._token_expires_at = _decode_jwt_exp(token)
        return token

    async def _get_json(
        self,
        client: httpx.AsyncClient,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        allow_not_found: bool = False,
    ) -> Any:
        token = await self.obtain_bearer_token(client)
        resp = await client.get(
            f"{self.base_url}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=30.0,
        )
        if resp.status_code == 204 or not resp.content or not resp.text.strip():
            return None
        if allow_not_found and resp.status_code in (403, 404):
            logger.info("Garmin optional endpoint %s returned HTTP %s; skipping.", path, resp.status_code)
            return None
        if not resp.is_success:
            logger.warning("Garmin API HTTP %s from %s: %s", resp.status_code, path, resp.text[:250])
            raise RuntimeError(f"HTTP {resp.status_code} from {path}")
        try:
            return resp.json()
        except ValueError as exc:
            logger.warning("Invalid JSON from Garmin %s: %s", path, resp.text[:160])
            raise RuntimeError(f"Invalid JSON from {path}") from exc

    async def _get_bytes(self, client: httpx.AsyncClient, path: str) -> bytes:
        token = await self.obtain_bearer_token(client)
        max_upload_mb = config.settings.max_upload_mb
        max_bytes = max(1, max_upload_mb) * 1024 * 1024
        async with client.stream(
            "GET",
            f"{self.base_url}{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/zip, application/x-zip-compressed, application/octet-stream",
            },
            timeout=60.0,
        ) as resp:
            if not resp.is_success:
                raise RuntimeError(f"HTTP {resp.status_code} downloading {path}")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise DomainError(
                        "GARMIN_DOWNLOAD_TOO_LARGE",
                        f"Download from {path} exceeded {max_upload_mb} MB limit.",
                        status_code=413,
                        max_mb=max_upload_mb,
                    )
                chunks.append(chunk)
            return b"".join(chunks)

    async def sync_recent_data(
        self,
        days_back: int = 14,
        include_fit_files: bool = True,
        switch_data_mode: bool = True,
    ) -> dict[str, Any]:
        if not self.is_configured():
            raise DomainError(
                "GARMIN_KEY_NOT_CONFIGURED",
                "Garmin Personal API key is not configured.",
                status_code=400,
            )

        end_d = date.today()
        start_d = end_d - timedelta(days=max(1, days_back))
        start_s, end_s = start_d.isoformat(), end_d.isoformat()
        summary: dict[str, Any] = {
            "activities_synced": 0,
            "health_days_synced": 0,
            "sleep_days_synced": 0,
            "errors": [],
            "warnings": [],
        }

        # Preload existing activity IDs that already have tracks so incremental syncs don't re-download FIT files
        with get_conn() as conn:
            existing_with_tracks = {
                r["external_id"]
                for r in conn.execute(
                    "SELECT DISTINCT a.external_id FROM activities a JOIN activity_tracks t ON t.activity_id = a.id WHERE a.external_id IS NOT NULL"
                ).fetchall()
            }

        async with httpx.AsyncClient() as client:
            await self.obtain_bearer_token(client)

            # 1. Activities (paginated across the full requested date range, capped at MAX_ACTIVITY_PAGES)
            try:
                page_start = 0
                page_size = 100
                pages_fetched = 0
                while pages_fetched < MAX_ACTIVITY_PAGES:
                    acts = await self._get_json(
                        client,
                        "/activitylist-service/activities/search/activities",
                        params={
                            "start": page_start,
                            "limit": page_size,
                            "startDate": start_s,
                            "endDate": end_s,
                        },
                    )
                    if not isinstance(acts, list) or not acts:
                        break
                    pages_fetched += 1
                    for item in acts:
                        try:
                            ext_id = f"garmin_{item.get('activityId')}"
                            need_fit = include_fit_files and (ext_id not in existing_with_tracks)
                            act_warnings = await self._upsert_api_activity(client, item, need_fit)
                            if act_warnings:
                                summary["warnings"].extend(act_warnings)
                            summary["activities_synced"] += 1
                        except Exception as exc:
                            logger.warning(
                                "Garmin activity %s sync error (%s): %s",
                                item.get("activityId"),
                                type(exc).__name__,
                                str(exc)[:250],
                            )
                            summary["errors"].append(
                                structured_msg(
                                    "GARMIN_ACTIVITY_SYNC_ERROR",
                                    f"Activity {item.get('activityId')} sync failed.",
                                    activity_id=str(item.get("activityId") or ""),
                                    reason=type(exc).__name__,
                                )
                            )
                    if len(acts) < page_size:
                        break
                    page_start += page_size
                else:
                    logger.warning("Garmin activity pagination reached safety cap of %d pages.", MAX_ACTIVITY_PAGES)
                    summary["warnings"].append(
                        structured_msg(
                            "GARMIN_PAGE_CAP_REACHED",
                            f"Activity sync stopped at the {MAX_ACTIVITY_PAGES}-page safety cap. Narrow the date range to fetch older activities.",
                            pages=MAX_ACTIVITY_PAGES,
                        )
                    )
            except Exception as exc:
                logger.warning("Garmin activity list error (%s): %s", type(exc).__name__, str(exc)[:250])
                summary["errors"].append(
                    structured_msg(
                        "GARMIN_ACTIVITY_LIST_ERROR",
                        "Activity list sync failed.",
                        reason=type(exc).__name__,
                    )
                )

            # 2. Range health metrics in <= 28-day chunks so multi-month / multi-year syncs succeed
            daily_map: dict[str, dict[str, Any]] = {}
            synced_sleep_dates: set[str] = set()

            def ensure_day(d_str: str) -> dict[str, Any]:
                return daily_map.setdefault(d_str, {"date": d_str, "source": "garmin_api"})

            chunk_end = end_d
            invalid_bp_counter = [0]
            while chunk_end >= start_d:
                chunk_start = max(start_d, chunk_end - timedelta(days=27))
                cs, ce = chunk_start.isoformat(), chunk_end.isoformat()

                for ep, params, handler in (
                    (f"/usersummary-service/stats/steps/daily/{cs}/{ce}", None, "steps"),
                    (f"/usersummary-service/stats/stress/daily/{cs}/{ce}", None, "stress"),
                    (f"/hrv-service/hrv/daily/{cs}/{ce}", None, "hrv"),
                    (f"/metrics-service/metrics/maxmet/daily/{cs}/{ce}", None, "vo2"),
                    ("/usersummary-service/v2/dailysummaries", {"startDate": cs, "endDate": ce}, "daily_summaries"),
                    ("/wellness-service/wellness/bodyBattery/reports/daily", {"startDate": cs, "endDate": ce}, "body_battery"),
                    (f"/weight-service/weight/range/{cs}/{ce}", {"includeAll": "true"}, "weight"),
                    (f"/bloodpressure-service/bloodpressure/range/{cs}/{ce}", {"includeAll": "true"}, "blood_pressure"),
                ):
                    try:
                        data = await self._get_json(
                            client,
                            ep,
                            params=params,
                            allow_not_found=(handler == "blood_pressure"),
                        )
                        self._merge_range_health(
                            data,
                            handler,
                            ensure_day,
                            invalid_bp_counter=invalid_bp_counter,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Garmin health %s (%s..%s) error (%s): %s",
                            handler,
                            cs,
                            ce,
                            type(exc).__name__,
                            str(exc)[:250],
                        )
                        summary["errors"].append(
                            structured_msg(
                                "GARMIN_HEALTH_RANGE_ERROR",
                                f"Health {handler} ({cs}..{ce}) sync failed.",
                                endpoint=handler,
                                reason=type(exc).__name__,
                            )
                        )

                # Sleep range summaries (batch)
                try:
                    sleep_sum = await self._get_json(
                        client,
                        "/sleep-service/sleep/dailySleepSummariesByDate",
                        params={"startDate": cs, "endDate": ce},
                    )
                    if isinstance(sleep_sum, dict):
                        items = sleep_sum.get("dailySleepDTOs") or sleep_sum.get("data") or []
                    elif isinstance(sleep_sum, list):
                        items = sleep_sum
                    else:
                        items = []
                    for dto in items:
                        if isinstance(dto, dict):
                            inner = dto.get("dailySleepDTO") or dto
                            c_date = inner.get("calendarDate")
                            if c_date and int(inner.get("sleepTimeSeconds") or 0) > 0:
                                sleep_d = str(c_date)[:10]
                                self._upsert_sleep(sleep_d, dto)
                                synced_sleep_dates.add(sleep_d)
                except Exception as exc:
                    logger.warning("Sleep summary %s..%s skipped (%s): %s", cs, ce, type(exc).__name__, str(exc)[:250])
                    summary["warnings"].append(
                        structured_msg(
                            "GARMIN_SLEEP_ERROR",
                            f"Sleep summary {cs}..{ce} skipped.",
                            date=f"{cs}..{ce}",
                            reason=type(exc).__name__,
                        )
                    )

                chunk_end = chunk_start - timedelta(days=1)

            if invalid_bp_counter[0] > 0:
                logger.warning(
                    "Skipped %d invalid Garmin blood pressure reading(s) during sync.",
                    invalid_bp_counter[0],
                )

            # 3. Fitness age (latest day)
            try:
                fa = await self._get_json(client, f"/fitnessage-service/fitnessage/v2/{end_s}")
                if isinstance(fa, dict) and fa.get("fitnessAge") is not None:
                    ensure_day(end_s)["fitness_age"] = int(round(float(fa["fitnessAge"])))
            except Exception as exc:
                logger.warning("Fitness age skipped (%s): %s", type(exc).__name__, str(exc)[:250])
                summary["warnings"].append(
                    structured_msg(
                        "GARMIN_FITNESS_AGE_SKIPPED",
                        "Fitness age skipped.",
                        reason=type(exc).__name__,
                    )
                )

            # 4. Per-day detailed sleep only for the most recent 7 days (gives sleepScores/levels if missing in range summary)
            cur = max(start_d, end_d - timedelta(days=6))
            while cur <= end_d:
                d_str = cur.isoformat()
                try:
                    sl = await self._get_json(client, "/sleep-service/sleep/dailySleep", params={"date": d_str})
                    if isinstance(sl, dict):
                        inner = sl.get("dailySleepDTO") or sl
                        if int(inner.get("sleepTimeSeconds") or 0) > 0:
                            self._upsert_sleep(d_str, sl)
                            synced_sleep_dates.add(d_str)
                except Exception as exc:
                    logger.warning("Sleep details %s skipped (%s): %s", d_str, type(exc).__name__, str(exc)[:250])
                    summary["warnings"].append(
                        structured_msg(
                            "GARMIN_SLEEP_ERROR",
                            f"Sleep details {d_str} skipped.",
                            date=d_str,
                            reason=type(exc).__name__,
                        )
                    )
                cur += timedelta(days=1)

            summary["sleep_days_synced"] = len(synced_sleep_dates)

            with get_conn() as conn:
                for d_str, row in daily_map.items():
                    self._upsert_daily_health(conn, d_str, row)
                    summary["health_days_synced"] += 1
                # Link overnight HRV onto sleep_records when sleep endpoint omits avgOvernightHrv
                conn.execute(
                    """
                    UPDATE sleep_records
                    SET avg_hrv = COALESCE(avg_hrv, (SELECT hrv_ms FROM daily_health WHERE daily_health.date = sleep_records.date))
                    WHERE avg_hrv IS NULL
                    """
                )
                conn.execute(
                    "INSERT INTO app_settings(key, value) VALUES ('last_sync_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (datetime.now(timezone.utc).isoformat(),),
                )
                detect_and_resolve_overlaps(conn)
                if (
                    switch_data_mode
                    and (
                        summary["activities_synced"] > 0
                        or summary["health_days_synced"] > 0
                        or summary["sleep_days_synced"] > 0
                    )
                ):
                    if ensure_personal_mode_on_write(conn):
                        summary["warnings"].append(auto_switch_personal_notice())
        return summary

    @staticmethod
    def _merge_range_health(
        data: Any,
        kind: str,
        ensure_day: Any,
        *,
        invalid_bp_counter: list[int] | None = None,
    ) -> None:
        if not data:
            return
        if isinstance(data, dict):
            if kind == "hrv":
                items = data.get("hrvSummaries", [])
            elif kind == "daily_summaries":
                items = data.get("data") or data.get("dailySummaries") or []
            elif kind == "weight":
                items = data.get("dailyWeightSummaries") or data.get("dateWeightList") or []
            elif kind == "blood_pressure":
                items = data.get("measurementSummaries") or data.get("measurements") or data.get("data") or []
            else:
                items = data.get("data") or []
        elif isinstance(data, list):
            items = data
        else:
            return

        if kind == "blood_pressure":
            bp_by_day: dict[str, tuple[list[float], list[float]]] = {}
            local_invalid = 0
            for entry in items:
                if not isinstance(entry, dict):
                    local_invalid += 1
                    continue
                meas_list = entry.get("measurements")
                if isinstance(meas_list, list) and meas_list:
                    for m in meas_list:
                        if not isinstance(m, dict):
                            local_invalid += 1
                            continue
                        sys_v = m.get("systolic")
                        dia_v = m.get("diastolic")
                        ts_raw = (
                            m.get("measurementTimestampLocal")
                            or m.get("measurementTimestampGMT")
                            or entry.get("startDate")
                            or entry.get("calendarDate")
                        )
                        if sys_v is None and dia_v is None:
                            continue
                        d_key = parse_iso_date_prefix(ts_raw)
                        validated = validate_blood_pressure(sys_v, dia_v)
                        if d_key is None or validated is None:
                            local_invalid += 1
                            continue
                        bucket = bp_by_day.setdefault(d_key, ([], []))
                        bucket[0].append(validated[0])
                        bucket[1].append(validated[1])
                else:
                    raw_sys = [v for v in (entry.get("systolic"), entry.get("highSystolic"), entry.get("lowSystolic")) if v is not None]
                    raw_dia = [v for v in (entry.get("diastolic"), entry.get("highDiastolic"), entry.get("lowDiastolic")) if v is not None]
                    if not raw_sys and not raw_dia:
                        continue
                    d_raw = (
                        entry.get("calendarDate")
                        or entry.get("startDate")
                        or entry.get("date")
                        or entry.get("measurementTimestampLocal")
                    )
                    d_key = parse_iso_date_prefix(d_raw)
                    sys_nums = [strict_finite_number(v) for v in raw_sys]
                    dia_nums = [strict_finite_number(v) for v in raw_dia]
                    if (
                        d_key is None
                        or not sys_nums
                        or not dia_nums
                        or any(v is None for v in sys_nums)
                        or any(v is None for v in dia_nums)
                    ):
                        local_invalid += 1
                        continue
                    sys_ok = [v for v in sys_nums if v is not None]
                    dia_ok = [v for v in dia_nums if v is not None]
                    # Check every component, not only the mean: -400, 600 and 100 average to an in-range 100.
                    if not all(BP_SYSTOLIC_MIN <= v <= BP_SYSTOLIC_MAX for v in sys_ok) or not all(
                        BP_DIASTOLIC_MIN <= v <= BP_DIASTOLIC_MAX for v in dia_ok
                    ):
                        local_invalid += 1
                        continue
                    avg_sys = sum(sys_ok) / len(sys_ok)
                    avg_dia = sum(dia_ok) / len(dia_ok)
                    validated = validate_blood_pressure(avg_sys, avg_dia)
                    if validated is None:
                        local_invalid += 1
                        continue
                    bucket = bp_by_day.setdefault(d_key, ([], []))
                    bucket[0].append(validated[0])
                    bucket[1].append(validated[1])
            for d_key, (s_list, d_list) in bp_by_day.items():
                row = ensure_day(d_key)
                row["bp_systolic"] = int(round(sum(s_list) / len(s_list)))
                row["bp_diastolic"] = int(round(sum(d_list) / len(d_list)))
            if local_invalid > 0:
                if invalid_bp_counter is not None:
                    invalid_bp_counter[0] += local_invalid
                else:
                    logger.warning("Skipped %d invalid Garmin blood pressure reading(s).", local_invalid)
            return

        for entry in items:
            if not isinstance(entry, dict):
                continue
            d_str = entry.get("calendarDate") or entry.get("date") or entry.get("summaryDate")
            if not d_str:
                continue
            row = ensure_day(str(d_str)[:10])
            if kind == "steps":
                row["steps"] = entry.get("totalSteps", row.get("steps"))
                row["step_goal"] = entry.get("stepGoal", row.get("step_goal"))
            elif kind == "stress":
                row["stress_avg"] = entry.get("overallStressLevel") or entry.get("avgStressLevel")
                row["stress_max"] = entry.get("maxStressLevel")
            elif kind == "hrv":
                row["hrv_ms"] = entry.get("lastNightAvg") or entry.get("weeklyAvg")
                row["hrv_status"] = entry.get("status")
            elif kind == "vo2":
                generic = entry.get("generic") or entry
                row["vo2_max"] = generic.get("vo2MaxPreciseValue") or generic.get("vo2MaxValue")
            elif kind == "body_battery":
                row["body_battery_charged"] = entry.get("charged", row.get("body_battery_charged"))
                row["body_battery_drained"] = entry.get("drained", row.get("body_battery_drained"))
                vals = [v[1] for v in (entry.get("bodyBatteryValuesArray") or []) if isinstance(v, list) and len(v) >= 2 and v[1] is not None]
                if vals:
                    row["body_battery_high"] = max(vals)
                    row["body_battery_low"] = min(vals)
            elif kind == "weight":
                src_obj = entry.get("latestWeight") if isinstance(entry.get("latestWeight"), dict) else entry
                w_grams = src_obj.get("weight") or entry.get("weight")
                if w_grams:
                    row["weight_kg"] = round(float(w_grams) / 1000.0, 2) if float(w_grams) > 250 else round(float(w_grams), 2)
                if src_obj.get("bodyFat") is not None:
                    row["body_fat_pct"] = round(float(src_obj["bodyFat"]), 1)
                if src_obj.get("muscleMass") is not None:
                    mm = float(src_obj["muscleMass"])
                    row["muscle_mass_kg"] = round(mm / 1000.0, 2) if mm > 200 else round(mm, 2)
                if src_obj.get("bmi") is not None:
                    row["bmi"] = round(float(src_obj["bmi"]), 1)
            elif kind == "daily_summaries":
                movement = entry.get("movement") if isinstance(entry.get("movement"), dict) else {}
                steps_raw = movement.get("steps")
                steps_obj = steps_raw if isinstance(steps_raw, dict) else {}
                calories = entry.get("calories") if isinstance(entry.get("calories"), dict) else {}
                hr_obj = entry.get("heartRate") if isinstance(entry.get("heartRate"), dict) else {}
                stress_obj = entry.get("stress") if isinstance(entry.get("stress"), dict) else {}
                bb_obj = entry.get("bodyBattery") if isinstance(entry.get("bodyBattery"), dict) else {}
                resp_obj = entry.get("respiration") if isinstance(entry.get("respiration"), dict) else {}
                pox_obj = entry.get("pulseOx") if isinstance(entry.get("pulseOx"), dict) else {}

                steps_val = steps_obj.get("value") if steps_obj else (steps_raw if isinstance(steps_raw, (int, float)) else None)
                step_goal_val = steps_obj.get("goal") if steps_obj else None

                row["steps"] = steps_val if steps_val is not None else entry.get("totalSteps", row.get("steps"))
                row["step_goal"] = step_goal_val if step_goal_val is not None else entry.get("dailyStepGoal", row.get("step_goal"))
                row["resting_hr"] = hr_obj.get("restingValue", entry.get("restingHeartRate", row.get("resting_hr")))
                row["min_hr"] = hr_obj.get("minValue", entry.get("minHeartRate", row.get("min_hr")))
                row["max_hr"] = hr_obj.get("maxValue", entry.get("maxHeartRate", row.get("max_hr")))
                row["stress_avg"] = stress_obj.get("avgLevel", entry.get("averageStressLevel", row.get("stress_avg")))
                row["stress_max"] = stress_obj.get("maxLevel", entry.get("maxStressLevel", row.get("stress_max")))
                row["spo2_avg"] = pox_obj.get("avgValue", entry.get("averageSpo2", row.get("spo2_avg")))
                row["respiration_avg"] = resp_obj.get("avgValue", entry.get("avgWakingRespirationValue", row.get("respiration_avg")))
                row["calories_active"] = calories.get("burnedActive", entry.get("activeKilocalories", row.get("calories_active")))
                row["calories_total"] = calories.get("burnedTotal", entry.get("totalKilocalories", row.get("calories_total")))
                row["body_battery_high"] = bb_obj.get("maxValue", entry.get("bodyBatteryHighestValue", row.get("body_battery_high")))
                row["body_battery_low"] = bb_obj.get("minValue", entry.get("bodyBatteryLowestValue", row.get("body_battery_low")))
                row["body_battery_charged"] = bb_obj.get("chargedValue", entry.get("bodyBatteryChargedValue", row.get("body_battery_charged")))
                row["body_battery_drained"] = bb_obj.get("drainedValue", entry.get("bodyBatteryDrainedValue", row.get("body_battery_drained")))

    @staticmethod
    def _upsert_daily_health(conn: Any, d_str: str, row: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO daily_health (
                date, source, steps, step_goal, resting_hr, min_hr, max_hr, hrv_ms, hrv_status,
                body_battery_high, body_battery_low, body_battery_charged, body_battery_drained,
                stress_avg, stress_max, spo2_avg, respiration_avg, calories_active, calories_total,
                hydration_ml, weight_kg, body_fat_pct, muscle_mass_kg, bmi, bp_systolic, bp_diastolic,
                vo2_max, fitness_age
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, source) DO UPDATE SET
                steps = COALESCE(excluded.steps, daily_health.steps),
                step_goal = COALESCE(excluded.step_goal, daily_health.step_goal),
                resting_hr = COALESCE(excluded.resting_hr, daily_health.resting_hr),
                min_hr = COALESCE(excluded.min_hr, daily_health.min_hr),
                max_hr = COALESCE(excluded.max_hr, daily_health.max_hr),
                hrv_ms = COALESCE(excluded.hrv_ms, daily_health.hrv_ms),
                hrv_status = COALESCE(excluded.hrv_status, daily_health.hrv_status),
                body_battery_high = COALESCE(excluded.body_battery_high, daily_health.body_battery_high),
                body_battery_low = COALESCE(excluded.body_battery_low, daily_health.body_battery_low),
                body_battery_charged = COALESCE(excluded.body_battery_charged, daily_health.body_battery_charged),
                body_battery_drained = COALESCE(excluded.body_battery_drained, daily_health.body_battery_drained),
                stress_avg = COALESCE(excluded.stress_avg, daily_health.stress_avg),
                stress_max = COALESCE(excluded.stress_max, daily_health.stress_max),
                spo2_avg = COALESCE(excluded.spo2_avg, daily_health.spo2_avg),
                respiration_avg = COALESCE(excluded.respiration_avg, daily_health.respiration_avg),
                calories_active = COALESCE(excluded.calories_active, daily_health.calories_active),
                calories_total = COALESCE(excluded.calories_total, daily_health.calories_total),
                weight_kg = COALESCE(excluded.weight_kg, daily_health.weight_kg),
                body_fat_pct = COALESCE(excluded.body_fat_pct, daily_health.body_fat_pct),
                muscle_mass_kg = COALESCE(excluded.muscle_mass_kg, daily_health.muscle_mass_kg),
                bmi = COALESCE(excluded.bmi, daily_health.bmi),
                bp_systolic = COALESCE(excluded.bp_systolic, daily_health.bp_systolic),
                bp_diastolic = COALESCE(excluded.bp_diastolic, daily_health.bp_diastolic),
                vo2_max = COALESCE(excluded.vo2_max, daily_health.vo2_max),
                fitness_age = COALESCE(excluded.fitness_age, daily_health.fitness_age)
            """,
            (
                d_str,
                row.get("source", "garmin_api"),
                row.get("steps"),
                row.get("step_goal"),
                row.get("resting_hr"),
                row.get("min_hr"),
                row.get("max_hr"),
                row.get("hrv_ms"),
                row.get("hrv_status"),
                row.get("body_battery_high"),
                row.get("body_battery_low"),
                row.get("body_battery_charged"),
                row.get("body_battery_drained"),
                row.get("stress_avg"),
                row.get("stress_max"),
                row.get("spo2_avg"),
                row.get("respiration_avg"),
                row.get("calories_active"),
                row.get("calories_total"),
                row.get("hydration_ml"),
                row.get("weight_kg"),
                row.get("body_fat_pct"),
                row.get("muscle_mass_kg"),
                row.get("bmi"),
                row.get("bp_systolic"),
                row.get("bp_diastolic"),
                row.get("vo2_max"),
                row.get("fitness_age"),
            ),
        )

    @staticmethod
    def _upsert_sleep(d_str: str, sl: dict[str, Any]) -> None:
        dto = sl.get("dailySleepDTO") if isinstance(sl.get("dailySleepDTO"), dict) else sl
        scores = dto.get("sleepScores", {}).get("overall", {}) if isinstance(dto.get("sleepScores"), dict) else {}
        start_val = dto.get("sleepStartTimestampLocal") or dto.get("sleepStartTimestampGMT") or ""
        end_val = dto.get("sleepEndTimestampLocal") or dto.get("sleepEndTimestampGMT") or ""
        if isinstance(start_val, (int, float)) and start_val > 1e11:
            start_val = datetime.fromtimestamp(start_val / 1000, tz=timezone.utc).isoformat()
        if isinstance(end_val, (int, float)) and end_val > 1e11:
            end_val = datetime.fromtimestamp(end_val / 1000, tz=timezone.utc).isoformat()
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO sleep_records (
                    date, sleep_start, sleep_end, duration_sec, deep_sec, light_sec, rem_sec,
                    awake_sec, sleep_score, sleep_quality, avg_hr, avg_hrv, avg_spo2,
                    avg_respiration, restless_moments, stages_json, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'garmin_api')
                ON CONFLICT(date, source) DO UPDATE SET
                    sleep_start = excluded.sleep_start,
                    sleep_end = excluded.sleep_end,
                    duration_sec = excluded.duration_sec,
                    deep_sec = excluded.deep_sec,
                    light_sec = excluded.light_sec,
                    rem_sec = excluded.rem_sec,
                    awake_sec = excluded.awake_sec,
                    sleep_score = COALESCE(excluded.sleep_score, sleep_records.sleep_score),
                    sleep_quality = COALESCE(excluded.sleep_quality, sleep_records.sleep_quality),
                    avg_hr = COALESCE(excluded.avg_hr, sleep_records.avg_hr),
                    avg_hrv = COALESCE(excluded.avg_hrv, sleep_records.avg_hrv),
                    avg_spo2 = COALESCE(excluded.avg_spo2, sleep_records.avg_spo2),
                    avg_respiration = COALESCE(excluded.avg_respiration, sleep_records.avg_respiration),
                    restless_moments = COALESCE(excluded.restless_moments, sleep_records.restless_moments),
                    stages_json = CASE
                        WHEN excluded.stages_json IN ('', '[]') AND sleep_records.stages_json NOT IN ('', '[]')
                        THEN sleep_records.stages_json
                        ELSE excluded.stages_json
                    END
                """,
                (
                    d_str,
                    str(start_val),
                    str(end_val),
                    int(dto.get("sleepTimeSeconds") or 0),
                    int(dto.get("deepSleepSeconds") or 0),
                    int(dto.get("lightSleepSeconds") or 0),
                    int(dto.get("remSleepSeconds") or 0),
                    int(dto.get("awakeSleepSeconds") or 0),
                    scores.get("value") or dto.get("sleepScore"),
                    scores.get("qualifierKey"),
                    dto.get("avgHeartRate") or dto.get("averageHeartRate"),
                    sl.get("avgOvernightHrv") or dto.get("avgOvernightHrv"),
                    dto.get("averageSpO2Value"),
                    dto.get("averageRespirationValue"),
                    sl.get("restlessMomentsCount") or dto.get("awakeCount"),
                    json.dumps(sl.get("sleepLevels") or dto.get("sleepLevels") or []),
                ),
            )

    async def _upsert_api_activity(
        self, client: httpx.AsyncClient, item: dict[str, Any], include_fit_files: bool
    ) -> list[dict[str, Any]]:
        ext_id = f"garmin_{item.get('activityId')}"
        act_type = (item.get("activityType", {}) or {}).get("typeKey", "other")
        name = item.get("activityName") or act_type
        warnings: list[dict[str, Any]] = []
        raw_gmt = item.get("startTimeGMT") or item.get("beginTimestamp")
        start_time, start_estimated = normalize_utc_iso(raw_gmt, label=ext_id)
        if start_estimated:
            warnings.append(
                structured_msg(
                    "MISSING_START_TIME",
                    f"{name} ({ext_id}): Missing start time – using estimated timestamp.",
                    name=f"{name} ({ext_id})",
                )
            )
        parsed_fit: dict[str, Any] | None = None

        if include_fit_files and item.get("hasPolyline", True):
            try:
                raw_fit = await self._get_bytes(client, f"/download-service/files/activity/{item['activityId']}")
                parsed_fit = parse_fit_bytes(raw_fit, filename=f"{name}.fit")
            except Exception as exc:
                logger.warning("FIT download skipped for %s (%s): %s", ext_id, type(exc).__name__, str(exc)[:250])
                warnings.append(
                    structured_msg(
                        "FIT_DOWNLOAD_SKIPPED",
                        f"FIT download skipped for {ext_id}.",
                        activity_id=ext_id,
                        reason=type(exc).__name__,
                    )
                )

        tracks = parsed_fit["tracks"] if parsed_fit else []
        device_name = (parsed_fit or {}).get("device_name") or item.get("deviceId") or "Garmin Connect"
        device_type = (parsed_fit or {}).get("device_type") or ("alpha" if "alpha" in str(device_name).lower() else "watch")

        with get_conn() as conn:
            act_id = upsert_activity(
                conn,
                external_id=ext_id,
                source="garmin_api",
                device_name=str(device_name),
                device_type=device_type,
                name=name,
                activity_type=act_type,
                start_time=start_time,
                start_time_estimated=start_estimated,
                duration_sec=optional_float(item.get("duration")),
                moving_duration_sec=optional_float(
                    item.get("movingDuration") if item.get("movingDuration") is not None else item.get("duration")
                ),
                distance_m=optional_float(item.get("distance")),
                elevation_gain_m=optional_float(item.get("elevationGain")),
                elevation_loss_m=optional_float(item.get("elevationLoss")),
                avg_speed_mps=optional_float(item.get("averageSpeed")),
                max_speed_mps=optional_float(item.get("maxSpeed")),
                avg_hr=item.get("averageHR"),
                max_hr=item.get("maxHR"),
                calories=item.get("calories"),
                avg_cadence=item.get("averageRunningCadenceInStepsPerMinute"),
                avg_power=item.get("avgPower"),
                training_effect_aerobic=item.get("aerobicTrainingEffect"),
                training_effect_anaerobic=item.get("anaerobicTrainingEffect"),
                has_gps=bool(tracks),
                raw_metadata=item,
                preserve_device_on_update=(parsed_fit is None),
            )
            if tracks:
                replace_own_activity_tracks(conn, act_id, tracks)
        return warnings
