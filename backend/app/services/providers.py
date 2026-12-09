from __future__ import annotations

import base64
import json
import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from .. import config
from ..db import get_conn
from .geo import haversine_m
from .priority import detect_and_resolve_overlaps, normalize_utc_iso

logger = logging.getLogger(__name__)

OAUTH_PROVIDERS: dict[str, dict[str, str]] = {
    "oura": {
        "label": "Oura Ring",
        "auth_type": "oauth2",
        "authorize_url": "https://cloud.ouraring.com/oauth/authorize",
        "token_url": "https://api.ouraring.com/oauth/token",
        "scope": "email personal daily heartrate workout tag spo2 stress heart_health",
    },
    "withings": {
        "label": "Withings",
        "auth_type": "oauth2",
        "authorize_url": "https://account.withings.com/oauth2_user/authorize2",
        "token_url": "https://wbsapi.withings.net/v2/oauth2",
        "scope": "user.metrics",
    },
    "strava": {
        "label": "Strava",
        "auth_type": "oauth2",
        "authorize_url": "https://www.strava.com/oauth/authorize",
        "token_url": "https://www.strava.com/api/v3/oauth/token",
        "scope": "read,activity:read_all",
    },
    "intervals": {
        "label": "Intervals.icu",
        "auth_type": "api_key",
        "authorize_url": "",
        "token_url": "",
        "scope": "",
    },
}


def _env_credentials(provider: str) -> tuple[str, str, str]:
    if provider == "oura":
        return config.settings.oura_client_id, config.settings.oura_client_secret, ""
    if provider == "withings":
        return config.settings.withings_client_id, config.settings.withings_client_secret, ""
    if provider == "strava":
        return config.settings.strava_client_id, config.settings.strava_client_secret, ""
    if provider == "intervals":
        return "", "", config.settings.intervals_api_key
    return "", "", ""


def get_provider_record(provider: str) -> dict[str, Any]:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta:
        raise ValueError(f"Ukjent leverandør: {provider}")
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM provider_tokens WHERE provider = ?", (provider,)).fetchone()
    env_cid, env_csec, env_key = _env_credentials(provider)
    if row:
        d = dict(row)
        d["client_id"] = d.get("client_id") or env_cid
        d["client_secret"] = d.get("client_secret") or env_csec
        if provider == "intervals" and not d.get("access_token") and env_key:
            d["access_token"] = env_key
        return d
    return {
        "provider": provider,
        "auth_type": meta["auth_type"],
        "client_id": env_cid,
        "client_secret": env_csec,
        "access_token": env_key if provider == "intervals" else "",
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


def build_authorize_url(provider: str, redirect_uri: str, frontend_origin: str = "") -> str:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta or meta["auth_type"] != "oauth2":
        raise ValueError(f"{provider} bruker ikke OAuth 2.0")
    normalized_origin = frontend_origin.strip().rstrip("/")
    if normalized_origin and not config.settings.is_allowed_origin(normalized_origin):
        raise ValueError("Ugyldig frontend_origin.")
    rec = get_provider_record(provider)
    if not rec["client_id"] or not rec["client_secret"]:
        raise RuntimeError(f"Mangler Client ID og Client Secret for {meta['label']}.")

    state = secrets.token_urlsafe(24)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"oauth_state_{provider}", json.dumps({"state": state, "redirect_uri": redirect_uri, "frontend": normalized_origin})),
        )

    params = {
        "response_type": "code",
        "client_id": rec["client_id"],
        "redirect_uri": redirect_uri,
        "scope": meta["scope"],
        "state": state,
    }
    if provider == "strava":
        params["approval_prompt"] = "auto"
    return f"{meta['authorize_url']}?{urlencode(params)}"


async def exchange_oauth_code(provider: str, code: str, state: str | None) -> str:
    meta = OAUTH_PROVIDERS.get(provider)
    if not meta or meta["auth_type"] != "oauth2":
        raise ValueError(f"Ugyldig OAuth2-leverandør: {provider}")

    rec = get_provider_record(provider)
    with get_conn() as conn:
        st_row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (f"oauth_state_{provider}",)).fetchone()
        conn.execute("DELETE FROM app_settings WHERE key = ?", (f"oauth_state_{provider}",))
    if not st_row:
        raise RuntimeError("Mangler eller utløpt OAuth state i sesjonen.")
    st_data = json.loads(st_row["value"])
    expected_state = st_data.get("state")
    if not expected_state or not state or not secrets.compare_digest(state, expected_state):
        raise RuntimeError("Ugyldig OAuth state-parameter.")
    redirect_uri = st_data.get("redirect_uri", "")
    frontend_origin = (st_data.get("frontend") or "").strip().rstrip("/")
    if frontend_origin and not config.settings.is_allowed_origin(frontend_origin):
        raise RuntimeError("Ugyldig redirect-mål i OAuth state.")

    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": rec["client_id"],
        "client_secret": rec["client_secret"],
        "redirect_uri": redirect_uri,
    }
    if provider == "withings":
        form["action"] = "requesttoken"

    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(meta["token_url"], data=form)
        resp.raise_for_status()
        payload = resp.json()

    if provider == "withings":
        if payload.get("status") != 0:
            raise RuntimeError(f"Withings token-feil: {payload}")
        payload = payload.get("body") or {}

    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token", "")
    if not access_token:
        raise RuntimeError(f"Mottok ikke access_token fra {meta['label']}.")

    if payload.get("expires_at"):
        exp_dt = datetime.fromtimestamp(float(payload["expires_at"]), tz=timezone.utc)
    else:
        exp_sec = int(payload.get("expires_in", 86400))
        exp_dt = datetime.now(timezone.utc) + timedelta(seconds=exp_sec)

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
        raise RuntimeError(f"{OAUTH_PROVIDERS[provider]['label']} er ikke koblet til.")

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
    }
    if provider == "withings":
        form["action"] = "requesttoken"

    resp = await client.post(meta["token_url"], data=form)
    resp.raise_for_status()
    payload = resp.json()
    if provider == "withings":
        if payload.get("status") != 0:
            raise RuntimeError(f"Withings refresh feilet: {payload}")
        payload = payload.get("body") or {}

    new_access = payload.get("access_token")
    new_refresh = payload.get("refresh_token") or refresh_tok
    if not new_access:
        raise RuntimeError(f"Kunne ikke fornye token for {meta['label']}.")

    exp_dt = (
        datetime.fromtimestamp(float(payload["expires_at"]), tz=timezone.utc)
        if payload.get("expires_at")
        else datetime.now(timezone.utc) + timedelta(seconds=int(payload.get("expires_in", 86400)))
    )
    with get_conn() as conn:
        conn.execute(
            "UPDATE provider_tokens SET access_token = ?, refresh_token = ?, expires_at = ?, updated_at = CURRENT_TIMESTAMP WHERE provider = ?",
            (new_access, new_refresh, exp_dt.isoformat(), provider),
        )
    return new_access


async def sync_provider(provider: str, days_back: int = 14) -> dict[str, Any]:
    if provider not in OAUTH_PROVIDERS:
        raise ValueError(f"Ukjent leverandør: {provider}")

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
            summary["errors"].append(f"{ep}: {exc}")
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
                    date, source, steps, resting_hr, hrv_ms, temp_deviation_c,
                    readiness_score, resilience_level, vascular_age,
                    calories_active, calories_total, respiration_avg, tags_json
                ) VALUES (?, 'oura', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                summary["warnings"].append(f"Oura {wid}: mangler starttid – bruker estimert tid.")
            dur = 0.0
            if st_raw and en:
                try:
                    dur = max(0.0, (datetime.fromisoformat(en) - datetime.fromisoformat(st_raw)).total_seconds())
                except ValueError:
                    pass
            dist = float(w.get("distance") or 0.0)
            avg_spd = dist / dur if dur > 0 else 0.0
            conn.execute(
                """
                INSERT INTO activities (
                    external_id, source, device_name, device_type, name, activity_type,
                    start_time, start_time_estimated, duration_sec, moving_duration_sec, distance_m, avg_speed_mps,
                    calories, has_gps, raw_metadata_json
                ) VALUES (?, 'oura', 'Oura Ring', 'ring', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(external_id) DO UPDATE SET
                    start_time = excluded.start_time,
                    start_time_estimated = excluded.start_time_estimated,
                    duration_sec = excluded.duration_sec,
                    distance_m = excluded.distance_m,
                    calories = excluded.calories
                """,
                (
                    wid,
                    f"Oura: {(w.get('activity') or 'workout').replace('_', ' ').title()}",
                    str(w.get("activity") or "other").lower(),
                    st,
                    1 if start_estimated else 0,
                    dur,
                    dur,
                    dist,
                    round(avg_spd, 3),
                    int(w["calories"]) if w.get("calories") else None,
                    json.dumps(w),
                ),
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
        raise RuntimeError(f"Withings API-feil: {payload}")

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
                INSERT INTO daily_health (date, source, weight_kg, body_fat_pct, bp_systolic, bp_diastolic)
                VALUES (?, 'withings', ?, ?, ?, ?)
                ON CONFLICT(date, source) DO UPDATE SET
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
    warnings: list[str] = []

    for item in items:
        sid = item.get("id")
        ext_id = f"strava_{sid}"
        points: list[dict[str, Any]] = []
        start_time_utc, start_estimated = normalize_utc_iso(item.get("start_date"), label=ext_id)
        if start_estimated:
            warnings.append(f"Strava {ext_id}: mangler UTC start_date – bruker estimert tid.")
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
                msg = f"Strava streams hoppet over for {sid} (HTTP {sr.status_code})"
                logger.warning(msg)
                warnings.append(msg)
        except Exception as exc:
            msg = f"Strava streams hoppet over for {sid}: {exc}"
            logger.warning(msg)
            warnings.append(msg)

        with get_conn() as conn:
            existing = conn.execute("SELECT id FROM activities WHERE external_id = ?", (ext_id,)).fetchone()
            if existing:
                act_id = existing["id"]
                has_retained = bool(
                    conn.execute("SELECT 1 FROM activity_tracks WHERE activity_id = ? LIMIT 1", (act_id,)).fetchone()
                )
                conn.execute(
                    """
                    UPDATE activities SET
                        name = ?, start_time = ?, start_time_estimated = ?,
                        distance_m = ?, duration_sec = ?, elevation_gain_m = ?,
                        avg_speed_mps = ?, avg_hr = ?, has_gps = ?
                    WHERE id = ?
                    """,
                    (
                        item.get("name") or "Strava Activity",
                        start_time_utc,
                        1 if start_estimated else 0,
                        float(item.get("distance") or 0),
                        float(item.get("elapsed_time") or 0),
                        float(item.get("total_elevation_gain") or 0),
                        float(item.get("average_speed") or 0),
                        int(round(item["average_heartrate"])) if item.get("average_heartrate") else None,
                        1 if (points or has_retained) else 0,
                        act_id,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO activities (
                        external_id, source, device_name, device_type, name, activity_type,
                        start_time, start_time_estimated, duration_sec, moving_duration_sec, distance_m,
                        elevation_gain_m, avg_speed_mps, max_speed_mps, avg_hr, max_hr,
                        calories, avg_power, has_gps, raw_metadata_json
                    ) VALUES (?, 'strava', ?, 'watch', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ext_id,
                        item.get("device_name") or "Strava",
                        item.get("name") or "Strava Activity",
                        str(item.get("sport_type") or item.get("type") or "other").lower(),
                        start_time_utc,
                        1 if start_estimated else 0,
                        float(item.get("elapsed_time") or 0),
                        float(item.get("moving_time") or item.get("elapsed_time") or 0),
                        float(item.get("distance") or 0),
                        float(item.get("total_elevation_gain") or 0),
                        float(item.get("average_speed") or 0),
                        float(item.get("max_speed") or 0),
                        int(round(item["average_heartrate"])) if item.get("average_heartrate") else None,
                        int(round(item["max_heartrate"])) if item.get("max_heartrate") else None,
                        int(round(item["calories"])) if item.get("calories") else None,
                        item.get("average_watts"),
                        1 if points else 0,
                        json.dumps(item),
                    ),
                )
                act_id = cur.lastrowid

            if points:
                conn.execute("DELETE FROM activity_tracks WHERE activity_id = ? AND merged_from_activity_id IS NULL", (act_id,))
                conn.execute(
                    "INSERT INTO activity_tracks (activity_id, track_name, track_role, color, points_json, waypoints_json, stats_json) VALUES (?, ?, 'primary', '#fc4c02', ?, '[]', ?)",
                    (
                        act_id,
                        item.get("name") or "Strava",
                        json.dumps(points),
                        json.dumps({"distance_m": item.get("distance"), "avg_speed_mps": item.get("average_speed")}),
                    ),
                )
        synced += 1

    return {"provider": "strava", "activities": synced, "errors": [], "warnings": warnings}


async def _fetch_intervals_streams(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    activity_id: Any,
    start_utc: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """Fetch GPS/HR/power/altitude streams for an Intervals.icu activity."""
    try:
        sr = await client.get(
            f"https://intervals.icu/api/v1/activity/{activity_id}/streams.json",
            headers=headers,
            params={"types": "time,latlng,altitude,heartrate,cadence,watts,velocity_smooth"},
        )
        if not sr.is_success:
            return [], f"Intervals streams hoppet over for {activity_id} (HTTP {sr.status_code})"
        raw = sr.json() or []
    except Exception as exc:
        return [], f"Intervals streams hoppet over for {activity_id}: {exc}"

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

    warnings: list[str] = []
    act_records: list[tuple[dict[str, Any], str, bool, list[dict[str, Any]]]] = []
    for a in acts:
        ext_id = f"intervals_{a.get('id')}"
        start_utc, start_estimated = normalize_utc_iso(a.get("start_date"), label=ext_id)
        if start_estimated:
            warnings.append(f"Intervals {ext_id}: mangler UTC start_date – bruker estimert tid.")
        pts, stream_warn = await _fetch_intervals_streams(client, headers, a.get("id"), start_utc)
        if stream_warn:
            logger.warning(stream_warn)
            warnings.append(stream_warn)
        act_records.append((a, start_utc, start_estimated, pts))

    with get_conn() as conn:
        for w in wellness:
            d_str = (w.get("id") or "")[:10]
            if not d_str:
                continue
            conn.execute(
                """
                INSERT INTO daily_health (date, source, steps, resting_hr, hrv_ms, weight_kg, spo2_avg, vo2_max)
                VALUES (?, 'intervals', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, source) DO UPDATE SET
                    steps = COALESCE(excluded.steps, daily_health.steps),
                    resting_hr = COALESCE(excluded.resting_hr, daily_health.resting_hr),
                    hrv_ms = COALESCE(excluded.hrv_ms, daily_health.hrv_ms),
                    weight_kg = COALESCE(excluded.weight_kg, daily_health.weight_kg),
                    spo2_avg = COALESCE(excluded.spo2_avg, daily_health.spo2_avg),
                    vo2_max = COALESCE(excluded.vo2_max, daily_health.vo2_max)
                """,
                (
                    d_str,
                    w.get("steps"),
                    w.get("restingHR"),
                    w.get("hrv"),
                    w.get("weight"),
                    w.get("spO2"),
                    w.get("vo2max"),
                ),
            )
            if w.get("sleepSecs"):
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
                        int(w["sleepSecs"]),
                        int(w["sleepScore"]) if w.get("sleepScore") else None,
                        w.get("restingHR"),
                        w.get("hrv"),
                    ),
                )

        for a, start_utc, start_estimated, pts in act_records:
            ext_id = f"intervals_{a.get('id')}"
            existing = conn.execute("SELECT id FROM activities WHERE external_id = ?", (ext_id,)).fetchone()
            if existing:
                act_id = existing["id"]
                has_retained = bool(
                    conn.execute("SELECT 1 FROM activity_tracks WHERE activity_id = ? LIMIT 1", (act_id,)).fetchone()
                )
                conn.execute(
                    """
                    UPDATE activities SET
                        name = ?, start_time = ?, start_time_estimated = ?,
                        duration_sec = ?, distance_m = ?, avg_hr = ?, has_gps = ?
                    WHERE id = ?
                    """,
                    (
                        a.get("name") or "Intervals Activity",
                        start_utc,
                        1 if start_estimated else 0,
                        float(a.get("elapsed_time") or a.get("moving_time") or 0),
                        float(a.get("distance") or 0),
                        a.get("average_heartrate"),
                        1 if (pts or has_retained) else 0,
                        act_id,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO activities (
                        external_id, source, device_name, device_type, name, activity_type,
                        start_time, start_time_estimated, duration_sec, moving_duration_sec, distance_m,
                        elevation_gain_m, avg_speed_mps, max_speed_mps, avg_hr, max_hr,
                        calories, avg_power, has_gps, raw_metadata_json
                    ) VALUES (?, 'intervals', 'Intervals.icu', 'watch', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ext_id,
                        a.get("name") or "Intervals Activity",
                        str(a.get("type") or "other").lower(),
                        start_utc,
                        1 if start_estimated else 0,
                        float(a.get("elapsed_time") or a.get("moving_time") or 0),
                        float(a.get("moving_time") or 0),
                        float(a.get("distance") or 0),
                        float(a.get("total_elevation_gain") or 0),
                        float(a.get("average_speed") or 0),
                        float(a.get("max_speed") or 0),
                        a.get("average_heartrate"),
                        a.get("max_heartrate"),
                        a.get("calories"),
                        a.get("icu_average_watts"),
                        1 if pts else 0,
                        json.dumps(a),
                    ),
                )
                act_id = cur.lastrowid

            if pts:
                conn.execute("DELETE FROM activity_tracks WHERE activity_id = ? AND merged_from_activity_id IS NULL", (act_id,))
                conn.execute(
                    "INSERT INTO activity_tracks (activity_id, track_name, track_role, color, points_json, waypoints_json, stats_json) VALUES (?, ?, 'primary', '#0ea5e9', ?, '[]', ?)",
                    (
                        act_id,
                        a.get("name") or "Intervals.icu",
                        json.dumps(pts),
                        json.dumps({"distance_m": a.get("distance"), "avg_speed_mps": a.get("average_speed")}),
                    ),
                )
    return {"provider": "intervals", "health_days": len(wellness), "activities": len(acts), "errors": [], "warnings": warnings}
