from __future__ import annotations

import base64
import hmac
import json
import logging
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlencode

import httpx

from .. import config
from ..db import get_conn, replace_own_activity_tracks, upsert_activity
from ..errors import DomainError, OAuthCallbackError, structured_msg
from .geo import haversine_m
from .numbers import (
    optional_float,
    parse_iso_date_prefix,
    sqlite_safe_int,
    sqlite_safe_number,
    validate_blood_pressure,
)
from .priority import detect_and_resolve_overlaps, normalize_utc_iso
from .sample_data import auto_switch_personal_notice, ensure_personal_mode_on_write

logger = logging.getLogger(__name__)

OAUTH_STATE_TTL_S = 600

OAUTH_PROVIDERS: dict[str, dict[str, Any]] = {
    "oura": {
        "label": "Oura Ring",
        "auth_type": "oauth2",
        "authorize_url": "https://cloud.ouraring.com/oauth/authorize",
        "token_url": "https://api.ouraring.com/oauth/token",
        "scope": "email personal daily heartrate workout tag spo2 stress heart_health",
        "env_client_id": "oura_client_id",
        "env_client_secret": "oura_client_secret",
        "env_api_key": "",
        "extra_authorize_params": {},
        "extra_token_params": {},
        "unwrap_body": False,
    },
    "withings": {
        "label": "Withings",
        "auth_type": "oauth2",
        "authorize_url": "https://account.withings.com/oauth2_user/authorize2",
        "token_url": "https://wbsapi.withings.net/v2/oauth2",
        "scope": "user.metrics",
        "env_client_id": "withings_client_id",
        "env_client_secret": "withings_client_secret",
        "env_api_key": "",
        "extra_authorize_params": {},
        "extra_token_params": {"action": "requesttoken"},
        "unwrap_body": True,
    },
    "strava": {
        "label": "Strava",
        "auth_type": "oauth2",
        "authorize_url": "https://www.strava.com/oauth/authorize",
        "token_url": "https://www.strava.com/api/v3/oauth/token",
        "scope": "read,activity:read_all",
        "env_client_id": "strava_client_id",
        "env_client_secret": "strava_client_secret",
        "env_api_key": "",
        "extra_authorize_params": {"approval_prompt": "auto"},
        "extra_token_params": {},
        "unwrap_body": False,
    },
    "intervals": {
        "label": "Intervals.icu",
        "auth_type": "api_key",
        "authorize_url": "",
        "token_url": "",
        "scope": "",
        "env_client_id": "",
        "env_client_secret": "",
        "env_api_key": "intervals_api_key",
        "extra_authorize_params": {},
        "extra_token_params": {},
        "unwrap_body": False,
    },
}


def _env_credentials(provider: str) -> tuple[str, str, str]:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta:
        return "", "", ""
    cid_attr = meta.get("env_client_id", "")
    csec_attr = meta.get("env_client_secret", "")
    key_attr = meta.get("env_api_key", "")
    return (
        getattr(config.settings, cid_attr, "") if cid_attr else "",
        getattr(config.settings, csec_attr, "") if csec_attr else "",
        getattr(config.settings, key_attr, "") if key_attr else "",
    )


def _resolve_token_expiry(payload: dict[str, Any], provider: str) -> datetime:
    if payload.get("expires_at"):
        return datetime.fromtimestamp(float(payload["expires_at"]), tz=timezone.utc)
    raw_exp = payload.get("expires_in")
    if raw_exp is None:
        logger.warning("OAuth response for %s omitted expires_in; defaulting expiry to 3600s.", provider)
        exp_sec = 3600
    else:
        exp_sec = int(raw_exp)
    return datetime.now(timezone.utc) + timedelta(seconds=exp_sec)


def get_provider_record(provider: str) -> dict[str, Any]:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta:
        raise DomainError("UNKNOWN_PROVIDER", f"Unknown provider: {provider}.", status_code=404, provider=provider)
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM provider_tokens WHERE provider = ?", (provider,)).fetchone()
    env_cid, env_csec, env_key = _env_credentials(provider)
    if row:
        d = dict(row)
        d["client_id"] = d.get("client_id") or env_cid
        d["client_secret"] = d.get("client_secret") or env_csec
        if meta["auth_type"] == "api_key" and not d.get("access_token") and env_key:
            d["access_token"] = env_key
        return d
    return {
        "provider": provider,
        "auth_type": meta["auth_type"],
        "client_id": env_cid,
        "client_secret": env_csec,
        "access_token": env_key if meta["auth_type"] == "api_key" else "",
        "refresh_token": "",
        "expires_at": None,
        "scope": meta["scope"],
        "extra_json": "{}",
        "last_sync_at": None,
    }


def save_provider_credentials(
    provider: str,
    *,
    client_id: str = "",
    client_secret: str = "",
    api_key: str = "",
) -> dict[str, Any]:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta:
        raise ValueError(f"Ukjent leverandør: {provider}")
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM provider_tokens WHERE provider = ?", (provider,)).fetchone()
        cid = client_id.strip() or (existing["client_id"] if existing else "")
        csec = client_secret.strip() or (existing["client_secret"] if existing else "")
        token = api_key.strip() if meta["auth_type"] == "api_key" else (existing["access_token"] if existing else "")
        conn.execute(
            """
            INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token, scope, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(provider) DO UPDATE SET
                client_id = excluded.client_id,
                client_secret = excluded.client_secret,
                access_token = COALESCE(NULLIF(excluded.access_token, ''), provider_tokens.access_token),
                updated_at = CURRENT_TIMESTAMP
            """,
            (provider, meta["auth_type"], cid, csec, token, meta["scope"]),
        )
    return get_provider_status(provider)


def get_provider_status(provider: str) -> dict[str, Any]:
    meta = OAUTH_PROVIDERS[provider]
    rec = get_provider_record(provider)
    has_creds = bool(rec["access_token"]) if meta["auth_type"] == "api_key" else bool(rec["client_id"] and rec["client_secret"])
    connected = bool(rec["access_token"])
    return {
        "provider": provider,
        "label": meta["label"],
        "auth_type": meta["auth_type"],
        "credentials_configured": has_creds,
        "connected": connected,
        "client_id": rec["client_id"] if meta["auth_type"] == "oauth2" else "",
        "last_sync_at": rec.get("last_sync_at"),
    }


def disconnect_provider(provider: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM provider_tokens WHERE provider = ?", (provider,))


def _is_oauth_state_expired(st_data: dict[str, Any]) -> bool:
    created_at = st_data.get("created_at")
    if not isinstance(created_at, (int, float)):
        return True
    return (time.time() - float(created_at)) > OAUTH_STATE_TTL_S


def _take_oauth_state(
    provider: str,
    state: str | None,
) -> tuple[Literal["missing", "invalid", "ok"], dict[str, Any] | None]:
    """Validate OAuth state without deleting on mismatch; delete compare-and-swap only when matched or expired/corrupt."""
    key = f"oauth_state_{provider}"
    with get_conn() as conn:
        st_row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        if not st_row:
            return "missing", None
        raw_value = st_row["value"]
        try:
            parsed = json.loads(raw_value)
        except Exception:
            conn.execute("DELETE FROM app_settings WHERE key = ? AND value = ?", (key, raw_value))
            return "missing", None
        if not isinstance(parsed, dict) or _is_oauth_state_expired(parsed):
            conn.execute("DELETE FROM app_settings WHERE key = ? AND value = ?", (key, raw_value))
            return "missing", None
        expected_state = parsed.get("state")
        if (
            not isinstance(expected_state, str)
            or not expected_state
            or not isinstance(state, str)
            or not state
            or not hmac.compare_digest(state.encode("utf-8"), expected_state.encode("utf-8"))
        ):
            return "invalid", parsed
        cur = conn.execute("DELETE FROM app_settings WHERE key = ? AND value = ?", (key, raw_value))
        if cur.rowcount != 1:
            return "missing", None
        return "ok", parsed


def pop_oauth_state_frontend(provider: str, state: str | None) -> str | None:
    """Validate state against the stored OAuth state for provider; delete and return frontend_origin only on match."""
    status, parsed = _take_oauth_state(provider, state)
    if status != "ok" or not parsed:
        return None
    return (parsed.get("frontend") or "").strip().rstrip("/")


def build_authorize_url(provider: str, redirect_uri: str, frontend_origin: str = "") -> str:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta or meta["auth_type"] != "oauth2":
        raise DomainError("OAUTH_NOT_SUPPORTED", f"{provider} does not use OAuth 2.0.", provider=provider)
    normalized_origin = frontend_origin.strip().rstrip("/")
    if normalized_origin and not config.settings.is_allowed_origin(normalized_origin):
        raise DomainError("INVALID_FRONTEND_ORIGIN", "Disallowed frontend_origin.")
    rec = get_provider_record(provider)
    if not rec["client_id"] or not rec["client_secret"]:
        raise DomainError(
            "OAUTH_MISSING_CREDENTIALS",
            f"Missing Client ID and Client Secret for {meta['label']}.",
            provider=meta["label"],
        )

    state = secrets.token_urlsafe(24)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (
                f"oauth_state_{provider}",
                json.dumps(
                    {
                        "state": state,
                        "redirect_uri": redirect_uri,
                        "frontend": normalized_origin,
                        "created_at": time.time(),
                    }
                ),
            ),
        )

    params = {
        "response_type": "code",
        "client_id": rec["client_id"],
        "redirect_uri": redirect_uri,
        "scope": meta["scope"],
        "state": state,
        **(meta.get("extra_authorize_params") or {}),
    }
    return f"{meta['authorize_url']}?{urlencode(params)}"


async def exchange_oauth_code(provider: str, code: str, state: str | None) -> str:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta or meta["auth_type"] != "oauth2":
        raise DomainError("OAUTH_NOT_SUPPORTED", f"Invalid OAuth2 provider: {provider}.", provider=provider)

    rec = get_provider_record(provider)
    st_status, st_data = _take_oauth_state(provider, state)
    if st_status == "missing" or not st_data:
        raise DomainError("OAUTH_STATE_MISSING", "Missing or expired OAuth state in session.")
    redirect_uri = st_data.get("redirect_uri", "")
    frontend_origin = (st_data.get("frontend") or "").strip().rstrip("/")
    origin_allowed = bool(frontend_origin and config.settings.is_allowed_origin(frontend_origin))
    if st_status == "invalid":
        raise OAuthCallbackError(
            "OAUTH_STATE_INVALID",
            "Invalid OAuth state parameter.",
            frontend_origin=frontend_origin if origin_allowed else "",
        )
    if frontend_origin and not origin_allowed:
        raise OAuthCallbackError(
            "OAUTH_INVALID_REDIRECT",
            "Invalid redirect target in OAuth state.",
            frontend_origin="",
        )

    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": rec["client_id"],
        "client_secret": rec["client_secret"],
        "redirect_uri": redirect_uri,
        **(meta.get("extra_token_params") or {}),
    }

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(meta["token_url"], data=form)
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:
        logger.warning("OAuth token exchange HTTP/JSON failed for %s: %s", provider, exc)
        raise OAuthCallbackError(
            "OAUTH_TOKEN_EXCHANGE_FAILED",
            f"Could not exchange authorization code for {meta['label']}.",
            frontend_origin=frontend_origin,
            provider=meta["label"],
        ) from exc

    if meta.get("unwrap_body"):
        if payload.get("status") != 0:
            logger.warning("OAuth token error body for %s: status=%s", provider, payload.get("status"))
            raise OAuthCallbackError(
                "OAUTH_TOKEN_EXCHANGE_FAILED",
                f"Token error from {meta['label']}.",
                frontend_origin=frontend_origin,
                provider=meta["label"],
            )
        payload = payload.get("body") or {}

    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token", "")
    if not access_token:
        logger.warning("OAuth token response missing access_token for %s", provider)
        raise OAuthCallbackError(
            "OAUTH_TOKEN_EXCHANGE_FAILED",
            f"Missing access_token from {meta['label']}.",
            frontend_origin=frontend_origin,
            provider=meta["label"],
        )

    exp_dt = _resolve_token_expiry(payload, provider)

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO provider_tokens (provider, auth_type, client_id, client_secret, access_token, refresh_token, expires_at, scope, updated_at)
            VALUES (?, 'oauth2', ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(provider) DO UPDATE SET
                access_token = excluded.access_token,
                refresh_token = COALESCE(NULLIF(excluded.refresh_token, ''), provider_tokens.refresh_token),
                expires_at = excluded.expires_at,
                updated_at = CURRENT_TIMESTAMP
            """,
            (provider, rec["client_id"], rec["client_secret"], access_token, refresh_token, exp_dt.isoformat(), meta["scope"]),
        )
    return frontend_origin or "/"


async def _ensure_valid_access_token(provider: str, client: httpx.AsyncClient) -> str:
    rec = get_provider_record(provider)
    token = rec.get("access_token") or ""
    if not token:
        raise RuntimeError(f"{OAUTH_PROVIDERS[provider]['label']} is not connected.")

    if rec["auth_type"] != "oauth2":
        return token

    exp_str = rec.get("expires_at")
    needs_refresh = False
    if exp_str:
        try:
            exp_dt = datetime.fromisoformat(exp_str)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= exp_dt - timedelta(minutes=3):
                needs_refresh = True
        except ValueError:
            pass

    if not needs_refresh:
        return token

    refresh_tok = rec.get("refresh_token") or ""
    if not refresh_tok:
        return token

    meta = OAUTH_PROVIDERS[provider]
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_tok,
        "client_id": rec["client_id"],
        "client_secret": rec["client_secret"],
        **(meta.get("extra_token_params") or {}),
    }

    resp = await client.post(meta["token_url"], data=form)
    resp.raise_for_status()
    payload = resp.json()
    if meta.get("unwrap_body"):
        if payload.get("status") != 0:
            status_val = payload.get("status")
            logger.warning("%s token refresh failed (status=%s): %s", meta["label"], status_val, str(payload)[:250])
            raise DomainError(
                "OAUTH_TOKEN_REFRESH_FAILED",
                f"{meta['label']} token refresh failed.",
                status_code=502,
                provider=meta["label"],
            )
        payload = payload.get("body") or {}

    new_access = payload.get("access_token")
    new_refresh = payload.get("refresh_token") or refresh_tok
    if not new_access:
        logger.warning("Could not refresh access token for %s: missing access_token", meta["label"])
        raise DomainError(
            "OAUTH_TOKEN_REFRESH_FAILED",
            f"Could not refresh token for {meta['label']}.",
            status_code=502,
            provider=meta["label"],
        )

    exp_dt = _resolve_token_expiry(payload, provider)
    with get_conn() as conn:
        conn.execute(
            "UPDATE provider_tokens SET access_token = ?, refresh_token = ?, expires_at = ?, updated_at = CURRENT_TIMESTAMP WHERE provider = ?",
            (new_access, new_refresh, exp_dt.isoformat(), provider),
        )
    return new_access


async def sync_provider(
    provider: str,
    days_back: int = 14,
    switch_data_mode: bool = True,
) -> dict[str, Any]:
    if provider not in OAUTH_PROVIDERS:
        raise DomainError("UNKNOWN_PROVIDER", f"Unknown provider: {provider}.", status_code=404, provider=provider)

    end_d = date.today()
    start_d = end_d - timedelta(days=max(1, days_back))
    start_s, end_s = start_d.isoformat(), end_d.isoformat()

    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await _ensure_valid_access_token(provider, client)
        if provider == "oura":
            res = await _sync_oura(client, token, start_s, end_s)
        elif provider == "withings":
            res = await _sync_withings(client, token, start_d, end_d)
        elif provider == "strava":
            res = await _sync_strava(client, token, start_d)
        else:
            res = await _sync_intervals(client, token, start_s, end_s)

    with get_conn() as conn:
        conn.execute(
            "UPDATE provider_tokens SET last_sync_at = ? WHERE provider = ?",
            (datetime.now(timezone.utc).isoformat(), provider),
        )
        overlaps = detect_and_resolve_overlaps(conn)
        wrote_any = any(
            int(res.get(k) or 0) > 0
            for k in ("activities", "workouts", "sleep_days", "health_days", "days")
        )
        if switch_data_mode and wrote_any and ensure_personal_mode_on_write(conn):
            res.setdefault("warnings", []).append(auto_switch_personal_notice())
    res["overlap_groups"] = overlaps
    return res


_OURA_PHASE_MAP: dict[str, tuple[float, str]] = {
    "1": (0.0, "deep"),
    "2": (1.0, "light"),
    "3": (2.0, "rem"),
    "4": (3.0, "awake"),
}


def _map_oura_sleep_phases(bedtime_start: str | None, phases_str: str | None) -> list[dict[str, Any]]:
    """Convert Oura 5-min hypnogram string ('1'..'4') to Garmin-compatible sleep level spans."""
    if not bedtime_start or not phases_str:
        return []
    try:
        start_dt = datetime.fromisoformat(bedtime_start.replace("Z", "+00:00"))
    except ValueError:
        return []

    spans: list[dict[str, Any]] = []
    i = 0
    n = len(phases_str)
    while i < n:
        ch = phases_str[i]
        j = i + 1
        while j < n and phases_str[j] == ch:
            j += 1
        mapped = _OURA_PHASE_MAP.get(ch)
        if mapped:
            level, stage = mapped
            spans.append({
                "startGMT": (start_dt + timedelta(minutes=5 * i)).isoformat(),
                "endGMT": (start_dt + timedelta(minutes=5 * j)).isoformat(),
                "activityLevel": level,
                "stage": stage,
            })
        i = j
    return spans


async def _sync_oura(client: httpx.AsyncClient, token: str, start_s: str, end_s: str) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    base = "https://api.ouraring.com/v2/usercollection"
    params = {"start_date": start_s, "end_date": end_s}
    summary = {"provider": "oura", "sleep_days": 0, "health_days": 0, "activities": 0, "errors": []}

    async def _fetch(ep: str) -> list[dict[str, Any]]:
        try:
            r = await client.get(f"{base}/{ep}", headers=headers, params=params)
            if r.status_code in (403, 404):
                return []
            r.raise_for_status()
            return r.json().get("data") or []
        except Exception as exc:
            logger.warning("Oura %s failed (%s): %s", ep, type(exc).__name__, str(exc)[:250])
            summary["errors"].append(
                structured_msg(
                    "OURA_ENDPOINT_ERROR",
                    f"Oura {ep} failed.",
                    endpoint=ep,
                    reason=type(exc).__name__,
                )
            )
            return []

    daily_sleep = await _fetch("daily_sleep")
    sleep_periods = await _fetch("sleep")
    readiness = await _fetch("daily_readiness")
    resilience = await _fetch("daily_resilience")
    cardio_age = await _fetch("daily_cardiovascular_age")
    daily_act = await _fetch("daily_activity")
    tags = await _fetch("enhanced_tag") or await _fetch("tag")
    workouts = await _fetch("workout")

    sleep_scores = {x.get("day"): x.get("score") for x in daily_sleep if x.get("day")}
    readiness_map = {x.get("day"): x for x in readiness if x.get("day")}
    resilience_map = {x.get("day"): x.get("level") for x in resilience if x.get("day")}
    vascular_map = {x.get("day"): x.get("vascular_age") for x in cardio_age if x.get("day")}
    act_map = {x.get("day"): x for x in daily_act if x.get("day")}

    tags_by_day: dict[str, list[str]] = {}
    for tg in tags:
        d_str = (tg.get("start_day") or tg.get("day") or "")[:10]
        label = tg.get("custom_name") or tg.get("tag_type_code") or tg.get("text")
        if d_str and label:
            tags_by_day.setdefault(d_str, []).append(str(label))

    # Pick primary sleep period per day (longest total_sleep_duration)
    best_sleep: dict[str, dict[str, Any]] = {}
    for sp in sleep_periods:
        d_str = (sp.get("day") or "")[:10]
        if not d_str:
            continue
        cur = best_sleep.get(d_str)
        if not cur or (sp.get("total_sleep_duration") or 0) > (cur.get("total_sleep_duration") or 0):
            best_sleep[d_str] = sp

    all_days = sorted(set(best_sleep) | set(readiness_map) | set(act_map) | set(resilience_map) | set(vascular_map))
    with get_conn() as conn:
        for d_str, sp in best_sleep.items():
            dur = int(sp.get("total_sleep_duration") or 0)
            if dur <= 0:
                continue
            rd = readiness_map.get(d_str, {})
            stages = _map_oura_sleep_phases(sp.get("bedtime_start"), sp.get("sleep_phase_5_min"))
            conn.execute(
                """
                INSERT INTO sleep_records (
                    date, source, sleep_start, sleep_end, duration_sec, deep_sec, light_sec, rem_sec,
                    awake_sec, sleep_score, avg_hr, avg_hrv, avg_respiration, restless_moments,
                    readiness_score, temp_deviation_c, tags_json, stages_json
                ) VALUES (?, 'oura', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, source) DO UPDATE SET
                    sleep_start = excluded.sleep_start,
                    sleep_end = excluded.sleep_end,
                    duration_sec = excluded.duration_sec,
                    deep_sec = excluded.deep_sec,
                    light_sec = excluded.light_sec,
                    rem_sec = excluded.rem_sec,
                    awake_sec = excluded.awake_sec,
                    sleep_score = COALESCE(excluded.sleep_score, sleep_records.sleep_score),
                    avg_hr = COALESCE(excluded.avg_hr, sleep_records.avg_hr),
                    avg_hrv = COALESCE(excluded.avg_hrv, sleep_records.avg_hrv),
                    avg_respiration = COALESCE(excluded.avg_respiration, sleep_records.avg_respiration),
                    readiness_score = COALESCE(excluded.readiness_score, sleep_records.readiness_score),
                    temp_deviation_c = COALESCE(excluded.temp_deviation_c, sleep_records.temp_deviation_c),
                    tags_json = excluded.tags_json,
                    stages_json = CASE
                        WHEN excluded.stages_json IN ('', '[]') AND sleep_records.stages_json NOT IN ('', '[]')
                        THEN sleep_records.stages_json
                        ELSE excluded.stages_json
                    END
                """,
                (
                    d_str,
                    sp.get("bedtime_start") or "",
                    sp.get("bedtime_end") or "",
                    dur,
                    int(sp.get("deep_sleep_duration") or 0),
                    int(sp.get("light_sleep_duration") or 0),
                    int(sp.get("rem_sleep_duration") or 0),
                    int(sp.get("awake_time") or 0),
                    sleep_scores.get(d_str),
                    round(float(sp["average_heart_rate"])) if sp.get("average_heart_rate") else None,
                    sp.get("average_hrv"),
                    sp.get("average_breath"),
                    sp.get("restless_periods"),
                    rd.get("score"),
                    rd.get("temperature_deviation"),
                    json.dumps(tags_by_day.get(d_str, [])),
                    json.dumps(stages),
                ),
            )
            summary["sleep_days"] += 1

        for d_str in all_days:
            sp = best_sleep.get(d_str, {})
            rd = readiness_map.get(d_str, {})
            ac = act_map.get(d_str, {})
            conn.execute(
                """
                INSERT INTO daily_health (
                    date, source, steps, step_goal, resting_hr, hrv_ms, temp_deviation_c,
                    readiness_score, resilience_level, vascular_age,
                    calories_active, calories_total, respiration_avg, tags_json
                ) VALUES (?, 'oura', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, source) DO UPDATE SET
                    steps = COALESCE(excluded.steps, daily_health.steps),
                    resting_hr = COALESCE(excluded.resting_hr, daily_health.resting_hr),
                    hrv_ms = COALESCE(excluded.hrv_ms, daily_health.hrv_ms),
                    temp_deviation_c = COALESCE(excluded.temp_deviation_c, daily_health.temp_deviation_c),
                    readiness_score = COALESCE(excluded.readiness_score, daily_health.readiness_score),
                    resilience_level = COALESCE(excluded.resilience_level, daily_health.resilience_level),
                    vascular_age = COALESCE(excluded.vascular_age, daily_health.vascular_age),
                    calories_active = COALESCE(excluded.calories_active, daily_health.calories_active),
                    calories_total = COALESCE(excluded.calories_total, daily_health.calories_total),
                    respiration_avg = COALESCE(excluded.respiration_avg, daily_health.respiration_avg),
                    tags_json = excluded.tags_json
                """,
                (
                    d_str,
                    ac.get("steps"),
                    sp.get("lowest_heart_rate"),
                    sp.get("average_hrv"),
                    rd.get("temperature_deviation"),
                    rd.get("score"),
                    resilience_map.get(d_str),
                    vascular_map.get(d_str),
                    ac.get("active_calories"),
                    ac.get("total_calories"),
                    sp.get("average_breath"),
                    json.dumps(tags_by_day.get(d_str, [])),
                ),
            )
            summary["health_days"] += 1

        summary["warnings"] = []
        for w in workouts:
            wid = f"oura_{w.get('id')}"
            st_raw = w.get("start_datetime") or ""
            en = w.get("end_datetime") or ""
            if st_raw:
                st, start_estimated = normalize_utc_iso(st_raw, label=wid)
            else:
                st = f"{w.get('day', start_s)}T12:00:00+00:00"
                start_estimated = True
                summary["warnings"].append(
                    structured_msg(
                        "MISSING_START_TIME",
                        f"Oura {wid}: Missing start time – using estimated timestamp.",
                        name=f"Oura {wid}",
                        provider="oura",
                        activity_id=wid,
                    )
                )
            dur: float | None = None
            if st_raw and en:
                try:
                    dur = max(0.0, (datetime.fromisoformat(en) - datetime.fromisoformat(st_raw)).total_seconds())
                except ValueError:
                    pass
            raw_dist = w.get("distance")
            dist: float | None = float(raw_dist) if raw_dist is not None else None
            # Oura workouts omit average speed; derive it from distance/duration when both are present.
            avg_spd: float | None = round(dist / dur, 3) if (dist is not None and dur is not None and dur > 0) else None
            upsert_activity(
                conn,
                external_id=wid,
                source="oura",
                device_name="Oura Ring",
                device_type="ring",
                name=f"Oura: {(w.get('activity') or 'workout').replace('_', ' ').title()}",
                activity_type=str(w.get("activity") or "other").lower(),
                start_time=st,
                start_time_estimated=start_estimated,
                duration_sec=dur,
                moving_duration_sec=dur,
                distance_m=dist,
                avg_speed_mps=avg_spd,
                calories=int(w["calories"]) if w.get("calories") else None,
                has_gps=False,
                raw_metadata=w,
            )
            summary["activities"] += 1
    return summary


async def _sync_withings(client: httpx.AsyncClient, token: str, start_d: date, end_d: date) -> dict[str, Any]:
    start_ts = int(datetime.combine(start_d, datetime.min.time(), tzinfo=timezone.utc).timestamp())
    end_ts = int(datetime.combine(end_d, datetime.max.time(), tzinfo=timezone.utc).timestamp())
    resp = await client.post(
        "https://wbsapi.withings.net/measure",
        headers={"Authorization": f"Bearer {token}"},
        data={
            "action": "getmeas",
            "category": 1,
            "meastypes": "1,6,8,9,10",
            "startdate": start_ts,
            "enddate": end_ts,
        },
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") != 0:
        status_val = payload.get("status")
        logger.warning("Withings API error (status=%s): %s", status_val, str(payload)[:250])
        raise DomainError(
            "WITHINGS_API_ERROR",
            "Withings API error.",
            status_code=502,
        )

    by_day: dict[str, dict[str, Any]] = {}
    for grp in (payload.get("body") or {}).get("measuregrps") or []:
        ts = grp.get("date")
        if not ts:
            continue
        d_str = datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
        day_row = by_day.setdefault(d_str, {})
        for m in grp.get("measures") or []:
            val = float(m["value"]) * (10 ** int(m["unit"]))
            t = int(m["type"])
            if t == 1:
                day_row["weight_kg"] = round(val, 2)
            elif t == 6:
                day_row["body_fat_pct"] = round(val, 1)
            elif t == 9:
                day_row["bp_diastolic"] = int(round(val))
            elif t == 10:
                day_row["bp_systolic"] = int(round(val))

    with get_conn() as conn:
        for d_str, row in by_day.items():
            conn.execute(
                """
                INSERT INTO daily_health (date, source, steps, step_goal, weight_kg, body_fat_pct, bp_systolic, bp_diastolic)
                VALUES (?, 'withings', NULL, NULL, ?, ?, ?, ?)
                ON CONFLICT(date, source) DO UPDATE SET
                    steps = NULL,
                    step_goal = NULL,
                    weight_kg = COALESCE(excluded.weight_kg, daily_health.weight_kg),
                    body_fat_pct = COALESCE(excluded.body_fat_pct, daily_health.body_fat_pct),
                    bp_systolic = COALESCE(excluded.bp_systolic, daily_health.bp_systolic),
                    bp_diastolic = COALESCE(excluded.bp_diastolic, daily_health.bp_diastolic)
                """,
                (
                    d_str,
                    row.get("weight_kg"),
                    row.get("body_fat_pct"),
                    row.get("bp_systolic"),
                    row.get("bp_diastolic"),
                ),
            )
    return {"provider": "withings", "health_days": len(by_day), "errors": []}


async def _sync_strava(client: httpx.AsyncClient, token: str, start_d: date) -> dict[str, Any]:
    after_ts = int(datetime.combine(start_d, datetime.min.time(), tzinfo=timezone.utc).timestamp())
    headers = {"Authorization": f"Bearer {token}"}
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        resp = await client.get(
            "https://www.strava.com/api/v3/athlete/activities",
            headers=headers,
            params={"after": after_ts, "page": page, "per_page": 100},
        )
        resp.raise_for_status()
        batch = resp.json() or []
        if not batch:
            break
        items.extend(batch)
        if len(batch) < 100 or page >= 10:
            break
        page += 1
    synced = 0
    warnings: list[dict[str, Any]] = []
    with get_conn() as conn:
        existing_with_own_tracks = {
            row["external_id"]
            for row in conn.execute(
                "SELECT DISTINCT a.external_id FROM activities a "
                "JOIN activity_tracks t ON t.activity_id = a.id "
                "WHERE a.external_id IS NOT NULL AND t.merged_from_activity_id IS NULL"
            ).fetchall()
        }

    for item in items:
        sid = item.get("id")
        ext_id = f"strava_{sid}"
        points: list[dict[str, Any]] = []
        start_time_utc, start_estimated = normalize_utc_iso(item.get("start_date"), label=ext_id)
        if start_estimated:
            warnings.append(
                structured_msg(
                    "MISSING_START_TIME",
                    f"{ext_id}: Missing start time – using estimated timestamp.",
                    name=ext_id,
                )
            )
        need_streams = ext_id not in existing_with_own_tracks
        if need_streams:
            try:
                sr = await client.get(
                    f"https://www.strava.com/api/v3/activities/{sid}/streams",
                    headers=headers,
                    params={"keys": "time,latlng,altitude,heartrate,cadence,watts,velocity_smooth", "key_by_type": "true"},
                )
                if sr.is_success:
                    streams = sr.json() or {}
                    latlng = (streams.get("latlng") or {}).get("data") or []
                    alt = (streams.get("altitude") or {}).get("data") or []
                    hr = (streams.get("heartrate") or {}).get("data") or []
                    cad = (streams.get("cadence") or {}).get("data") or []
                    watts = (streams.get("watts") or {}).get("data") or []
                    vel = (streams.get("velocity_smooth") or {}).get("data") or []
                    t_sec = (streams.get("time") or {}).get("data") or []
                    start_dt = datetime.fromisoformat(start_time_utc)
                    cum = 0.0
                    for idx, (lat, lon) in enumerate(latlng):
                        if idx > 0:
                            cum += haversine_m(latlng[idx - 1][0], latlng[idx - 1][1], lat, lon)
                        pt_t = (start_dt + timedelta(seconds=int(t_sec[idx]))).isoformat() if idx < len(t_sec) else None
                        points.append({
                            "lat": round(lat, 6),
                            "lon": round(lon, 6),
                            "ele_raw": round(float(alt[idx]), 1) if idx < len(alt) else None,
                            "ele_corrected": None,
                            "time": pt_t,
                            "speed_mps": round(float(vel[idx]), 2) if idx < len(vel) else None,
                            "hr": int(hr[idx]) if idx < len(hr) else None,
                            "cadence": float(cad[idx]) if idx < len(cad) else None,
                            "power": float(watts[idx]) if idx < len(watts) else None,
                            "dist_m": round(cum, 1),
                        })
                else:
                    logger.warning("Strava streams skipped for %s (HTTP %s)", sid, sr.status_code)
                    warnings.append(
                        structured_msg(
                            "STRAVA_STREAMS_SKIPPED",
                            f"Strava streams skipped for {sid} (HTTP {sr.status_code})",
                            activity_id=str(sid),
                            reason=f"HTTP {sr.status_code}",
                        )
                    )
            except Exception as exc:
                logger.warning("Strava streams skipped for %s (%s): %s", sid, type(exc).__name__, str(exc)[:250])
                warnings.append(
                    structured_msg(
                        "STRAVA_STREAMS_SKIPPED",
                        f"Strava streams skipped for {sid}.",
                        activity_id=str(sid),
                        reason=type(exc).__name__,
                    )
                )

        with get_conn() as conn:
            act_id = upsert_activity(
                conn,
                external_id=ext_id,
                source="strava",
                device_name=item.get("device_name") or "Strava",
                device_type="watch",
                name=item.get("name") or "Strava Activity",
                activity_type=str(item.get("sport_type") or item.get("type") or "other").lower(),
                start_time=start_time_utc,
                start_time_estimated=start_estimated,
                duration_sec=optional_float(item.get("elapsed_time")),
                moving_duration_sec=optional_float(
                    item.get("moving_time") if item.get("moving_time") is not None else item.get("elapsed_time")
                ),
                distance_m=optional_float(item.get("distance")),
                elevation_gain_m=optional_float(item.get("total_elevation_gain")),
                avg_speed_mps=optional_float(item.get("average_speed")),
                max_speed_mps=optional_float(item.get("max_speed")),
                avg_hr=int(round(item["average_heartrate"])) if item.get("average_heartrate") else None,
                max_hr=int(round(item["max_heartrate"])) if item.get("max_heartrate") else None,
                calories=int(round(item["calories"])) if item.get("calories") else None,
                avg_power=item.get("average_watts"),
                has_gps=bool(points),
                raw_metadata=item,
                reset_corrections_on_update=bool(points),
            )
            if points:
                replace_own_activity_tracks(
                    conn,
                    act_id,
                    [
                        {
                            "track_name": item.get("name") or "Strava",
                            "track_role": "primary",
                            "color": "#fc4c02",
                            "points": points,
                            "waypoints": [],
                            "stats": {"distance_m": item.get("distance"), "avg_speed_mps": item.get("average_speed")},
                        }
                    ],
                )
        synced += 1

    return {"provider": "strava", "activities": synced, "errors": [], "warnings": warnings}


async def _fetch_intervals_streams(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    activity_id: Any,
    start_utc: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Fetch GPS/HR/power/altitude streams for an Intervals.icu activity."""
    try:
        sr = await client.get(
            f"https://intervals.icu/api/v1/activity/{activity_id}/streams.json",
            headers=headers,
            params={"types": "time,latlng,altitude,heartrate,cadence,watts,velocity_smooth"},
        )
        if not sr.is_success:
            return [], structured_msg(
                "INTERVALS_STREAMS_SKIPPED",
                f"Intervals streams skipped for {activity_id} (HTTP {sr.status_code})",
                activity_id=str(activity_id),
                reason=f"HTTP {sr.status_code}",
            )
        raw = sr.json() or []
    except Exception as exc:
        logger.warning("Intervals streams skipped for %s (%s): %s", activity_id, type(exc).__name__, str(exc)[:250])
        return [], structured_msg(
            "INTERVALS_STREAMS_SKIPPED",
            f"Intervals streams skipped for {activity_id}.",
            activity_id=str(activity_id),
            reason=type(exc).__name__,
        )

    if isinstance(raw, list):
        by_type = {str(s.get("type") or s.get("name") or ""): s for s in raw if isinstance(s, dict)}
    elif isinstance(raw, dict):
        by_type = raw
    else:
        return [], None

    latlng_entry = by_type.get("latlng") or {}
    if isinstance(latlng_entry, dict):
        lats = latlng_entry.get("data") or []
        lons = latlng_entry.get("data2") or []
        coord_pairs: list[tuple[Any, Any]] = list(zip(lats, lons))
    elif isinstance(latlng_entry, list):
        coord_pairs = [(p[0], p[1]) if isinstance(p, (list, tuple)) and len(p) >= 2 else (None, None) for p in latlng_entry]
    else:
        coord_pairs = []

    if not coord_pairs:
        return [], None

    def _vals(key: str) -> list[Any]:
        entry = by_type.get(key)
        if isinstance(entry, dict):
            return entry.get("data") or []
        return entry if isinstance(entry, list) else []

    alt = _vals("altitude")
    hr = _vals("heartrate")
    cad = _vals("cadence")
    watts = _vals("watts")
    vel = _vals("velocity_smooth")
    t_sec = _vals("time")

    try:
        start_dt = datetime.fromisoformat(start_utc)
    except ValueError:
        start_dt = None

    points: list[dict[str, Any]] = []
    cum = 0.0
    for idx, (lat_v, lon_v) in enumerate(coord_pairs):
        if lat_v is None or lon_v is None:
            continue
        lat, lon = float(lat_v), float(lon_v)
        if points:
            cum += haversine_m(points[-1]["lat"], points[-1]["lon"], lat, lon)
        pt_t = (
            (start_dt + timedelta(seconds=int(t_sec[idx]))).isoformat()
            if start_dt is not None and idx < len(t_sec) and t_sec[idx] is not None
            else None
        )
        points.append({
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "ele_raw": round(float(alt[idx]), 1) if idx < len(alt) and alt[idx] is not None else None,
            "ele_corrected": None,
            "time": pt_t,
            "speed_mps": round(float(vel[idx]), 2) if idx < len(vel) and vel[idx] is not None else None,
            "hr": int(hr[idx]) if idx < len(hr) and hr[idx] is not None else None,
            "cadence": float(cad[idx]) if idx < len(cad) and cad[idx] is not None else None,
            "power": float(watts[idx]) if idx < len(watts) and watts[idx] is not None else None,
            "dist_m": round(cum, 1),
        })
    return points, None


async def _sync_intervals(client: httpx.AsyncClient, api_key: str, start_s: str, end_s: str) -> dict[str, Any]:
    auth_raw = base64.b64encode(f"API_KEY:{api_key}".encode("utf-8")).decode("ascii")
    headers = {"Authorization": f"Basic {auth_raw}"}
    base = "https://intervals.icu/api/v1/athlete/0"

    w_resp = await client.get(f"{base}/wellness", headers=headers, params={"oldest": start_s, "newest": end_s})
    w_resp.raise_for_status()
    wellness = w_resp.json() or []

    a_resp = await client.get(f"{base}/activities", headers=headers, params={"oldest": start_s, "newest": end_s})
    a_resp.raise_for_status()
    acts = a_resp.json() or []

    warnings: list[dict[str, Any]] = []
    with get_conn() as conn:
        existing_with_own_tracks = {
            row["external_id"]
            for row in conn.execute(
                "SELECT DISTINCT a.external_id FROM activities a "
                "JOIN activity_tracks t ON t.activity_id = a.id "
                "WHERE a.external_id IS NOT NULL AND t.merged_from_activity_id IS NULL"
            ).fetchall()
        }

    act_records: list[tuple[dict[str, Any], str, bool, list[dict[str, Any]]]] = []
    for a in acts:
        ext_id = f"intervals_{a.get('id')}"
        start_utc, start_estimated = normalize_utc_iso(a.get("start_date"), label=ext_id)
        if start_estimated:
            warnings.append(
                structured_msg(
                    "MISSING_START_TIME",
                    f"{ext_id}: Missing start time – using estimated timestamp.",
                    name=ext_id,
                )
            )
        pts: list[dict[str, Any]] = []
        if ext_id not in existing_with_own_tracks:
            pts, stream_warn = await _fetch_intervals_streams(client, headers, a.get("id"), start_utc)
            if stream_warn:
                logger.warning(stream_warn["message"])
                warnings.append(stream_warn)
        act_records.append((a, start_utc, start_estimated, pts))

    invalid_bp_count = 0
    with get_conn() as conn:
        for w in wellness:
            if not isinstance(w, dict):
                continue
            has_bp = w.get("systolic") is not None or w.get("diastolic") is not None
            d_str = parse_iso_date_prefix(w.get("id"))
            if not d_str:
                if has_bp:
                    invalid_bp_count += 1
                continue
            bp_sys: int | None = None
            bp_dia: int | None = None
            if has_bp:
                validated = validate_blood_pressure(w.get("systolic"), w.get("diastolic"))
                if validated is not None:
                    bp_sys = int(round(validated[0]))
                    bp_dia = int(round(validated[1]))
                else:
                    invalid_bp_count += 1
            conn.execute(
                """
                INSERT INTO daily_health (date, source, steps, step_goal, resting_hr, hrv_ms, weight_kg, spo2_avg, bp_systolic, bp_diastolic, vo2_max)
                VALUES (?, 'intervals', ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, source) DO UPDATE SET
                    steps = COALESCE(excluded.steps, daily_health.steps),
                    resting_hr = COALESCE(excluded.resting_hr, daily_health.resting_hr),
                    hrv_ms = COALESCE(excluded.hrv_ms, daily_health.hrv_ms),
                    weight_kg = COALESCE(excluded.weight_kg, daily_health.weight_kg),
                    spo2_avg = COALESCE(excluded.spo2_avg, daily_health.spo2_avg),
                    bp_systolic = COALESCE(excluded.bp_systolic, daily_health.bp_systolic),
                    bp_diastolic = COALESCE(excluded.bp_diastolic, daily_health.bp_diastolic),
                    vo2_max = COALESCE(excluded.vo2_max, daily_health.vo2_max)
                """,
                (
                    d_str,
                    sqlite_safe_number(w.get("steps")),
                    sqlite_safe_number(w.get("restingHR")),
                    sqlite_safe_number(w.get("hrv")),
                    sqlite_safe_number(w.get("weight")),
                    sqlite_safe_number(w.get("spO2")),
                    bp_sys,
                    bp_dia,
                    sqlite_safe_number(w.get("vo2max")),
                ),
            )
            # Unusable values (huge ints, inf, nested objects, strings) become NULL instead of raising inside
            # the shared transaction, which would roll back every other day and activity in this sync.
            sleep_secs = sqlite_safe_int(w.get("sleepSecs"))
            if sleep_secs:
                conn.execute(
                    """
                    INSERT INTO sleep_records (date, source, duration_sec, sleep_score, avg_hr, avg_hrv)
                    VALUES (?, 'intervals', ?, ?, ?, ?)
                    ON CONFLICT(date, source) DO UPDATE SET
                        duration_sec = excluded.duration_sec,
                        sleep_score = COALESCE(excluded.sleep_score, sleep_records.sleep_score),
                        avg_hr = COALESCE(excluded.avg_hr, sleep_records.avg_hr),
                        avg_hrv = COALESCE(excluded.avg_hrv, sleep_records.avg_hrv)
                    """,
                    (
                        d_str,
                        sleep_secs,
                        sqlite_safe_int(w.get("sleepScore")) or None,
                        sqlite_safe_number(w.get("restingHR")),
                        sqlite_safe_number(w.get("hrv")),
                    ),
                )

        if invalid_bp_count > 0:
            logger.warning("Skipped %d invalid Intervals.icu blood pressure reading(s).", invalid_bp_count)

        for a, start_utc, start_estimated, pts in act_records:
            ext_id = f"intervals_{a.get('id')}"
            act_id = upsert_activity(
                conn,
                external_id=ext_id,
                source="intervals",
                device_name="Intervals.icu",
                device_type="watch",
                name=a.get("name") or "Intervals Activity",
                activity_type=str(a.get("type") or "other").lower(),
                start_time=start_utc,
                start_time_estimated=start_estimated,
                duration_sec=optional_float(
                    a.get("elapsed_time") if a.get("elapsed_time") is not None else a.get("moving_time")
                ),
                moving_duration_sec=optional_float(a.get("moving_time")),
                distance_m=optional_float(a.get("distance")),
                elevation_gain_m=optional_float(a.get("total_elevation_gain")),
                avg_speed_mps=optional_float(a.get("average_speed")),
                max_speed_mps=optional_float(a.get("max_speed")),
                avg_hr=a.get("average_heartrate"),
                max_hr=a.get("max_heartrate"),
                calories=a.get("calories"),
                avg_power=a.get("icu_average_watts"),
                has_gps=bool(pts),
                raw_metadata=a,
                reset_corrections_on_update=bool(pts),
            )
            if pts:
                replace_own_activity_tracks(
                    conn,
                    act_id,
                    [
                        {
                            "track_name": a.get("name") or "Intervals.icu",
                            "track_role": "primary",
                            "color": "#0ea5e9",
                            "points": pts,
                            "waypoints": [],
                            "stats": {"distance_m": a.get("distance"), "avg_speed_mps": a.get("average_speed")},
                        }
                    ],
                )
    return {"provider": "intervals", "health_days": len(wellness), "activities": len(acts), "errors": [], "warnings": warnings}
