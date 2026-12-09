from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from .. import config

logger = logging.getLogger(__name__)

_COORD_RE = re.compile(
    r"^\s*([NSns])?\s*(-?\d{1,2}(?:[.,]\d+)?)\s*([NSns])?\s*[,;\s]+\s*([EWew])?\s*(-?\d{1,3}(?:[.,]\d+)?)\s*([EWew])?\s*$"
)


def parse_coordinates(query: str) -> tuple[float, float] | None:
    """Parse lat/lon coordinate strings like '61.4910, 8.8130' or 'N61.4910 E8.8130'."""
    m = _COORD_RE.match(query)
    if not m:
        return None
    ns_pre, lat_s, ns_post, ew_pre, lon_s, ew_post = m.groups()
    lat = float(lat_s.replace(",", "."))
    lon = float(lon_s.replace(",", "."))
    ns = (ns_pre or ns_post or "").upper()
    ew = (ew_pre or ew_post or "").upper()
    if ns == "S":
        lat = -abs(lat)
    if ew == "W":
        lon = -abs(lon)
    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
        return round(lat, 6), round(lon, 6)
    return None


async def geocode_query(query: str, limit: int = 6) -> list[dict[str, Any]]:
    """Resolve coordinates, Norwegian addresses/place names (Kartverket), or global places (Nominatim)."""
    q = query.strip()
    if not q:
        return []

    coords = parse_coordinates(q)
    if coords is not None:
        lat, lon = coords
        return [
            {
                "label": f"{lat:.5f}, {lon:.5f}",
                "subtitle": "GPS-koordinater (WGS84)",
                "lat": lat,
                "lon": lon,
                "source": "coordinates",
            }
        ]

    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=8.0) as client:
        # 1. Kartverket Adresse API
        try:
            r_addr = await client.get(
                "https://ws.geonorge.no/adresser/v1/sok",
                params={"sok": q, "treffPerSide": 3, "utkoordsys": 4258},
            )
            if r_addr.is_success:
                for item in (r_addr.json().get("adresser") or []):
                    rp = item.get("representasjonspunkt") or {}
                    lat, lon = rp.get("lat"), rp.get("lon")
                    if lat is not None and lon is not None:
                        results.append({
                            "label": item.get("adressetekst") or q,
                            "subtitle": f"{item.get('postnummer', '')} {item.get('poststed', '')} ({item.get('kommunenavn', '')})".strip(),
                            "lat": float(lat),
                            "lon": float(lon),
                            "source": "kartverket_address",
                        })
        except Exception as exc:
            logger.debug("Kartverket adresse lookup failed: %s", exc)

        # 2. Kartverket Stedsnavn API (mountains, lakes, cabins, places)
        try:
            r_place = await client.get(
                "https://ws.geonorge.no/stedsnavn/v1/navn",
                params={"sok": q, "treffPerSide": 4, "utkoordsys": 4258},
            )
            if r_place.is_success:
                for item in (r_place.json().get("navn") or []):
                    rp = item.get("representasjonspunkt") or {}
                    lon, lat = rp.get("øst"), rp.get("nord")
                    if lat is not None and lon is not None:
                        muni = (item.get("kommuner") or [{}])[0].get("kommunenavn", "")
                        kind = item.get("navneobjekttype") or ""
                        results.append({
                            "label": item.get("skrivemåte") or q,
                            "subtitle": f"{kind} · {muni}".strip(" ·"),
                            "lat": float(lat),
                            "lon": float(lon),
                            "source": "kartverket_place",
                        })
        except Exception as exc:
            logger.debug("Kartverket stedsnavn lookup failed: %s", exc)

        # 3. Global Nominatim fallback when few or no Norwegian hits
        if len(results) < 3:
            try:
                r_nom = await client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={"q": q, "format": "jsonv2", "limit": limit},
                    headers={"User-Agent": f"{config.settings.app_name}/0.1 (open-source route planner)"},
                )
                if r_nom.is_success:
                    for item in r_nom.json():
                        results.append({
                            "label": (item.get("display_name") or q).split(",")[0],
                            "subtitle": item.get("display_name") or "",
                            "lat": float(item["lat"]),
                            "lon": float(item["lon"]),
                            "source": "nominatim",
                        })
            except Exception as exc:
                logger.debug("Nominatim lookup failed: %s", exc)

    # Deduplicate near-identical coordinates
    deduped: list[dict[str, Any]] = []
    for r in results:
        if any(abs(r["lat"] - x["lat"]) < 0.0005 and abs(r["lon"] - x["lon"]) < 0.0005 for x in deduped):
            continue
        deduped.append(r)
        if len(deduped) >= limit:
            break
    return deduped
