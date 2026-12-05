"""Everything a film call sheet needs about a shoot day's set, in one request.

Callsheet Engine sends the set's street address and the shoot date; this answers with the exact
spot (Google geocoding), the nearest hospital (Google Places), sunrise and sunset, and the day's
weather from this engine's own blended, station-corrected forecast.

Callsheet Engine authenticates with an access key (WEATHER_ENGINE_API_KEY, sent as
"Authorization: Bearer <key>"); Google is called with GOOGLE_MAPS_KEY, which never leaves this
server. Both come from Secret Manager on Cloud Run.
"""

from __future__ import annotations

import hmac
import math
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from .config import Location

API_KEY_ENV = "WEATHER_ENGINE_API_KEY"
MAPS_KEY_ENV = "GOOGLE_MAPS_KEY"
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
TIMEZONE_URL = "https://maps.googleapis.com/maps/api/timezone/json"
NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
HOSPITAL_RADIUS_M = 40_000
CACHE_TTL_S = 20 * 60

_session = requests.Session()
_cache: dict[tuple, tuple[float, object]] = {}
_cache_lock = threading.Lock()


class MapsError(RuntimeError):
    """Google could not answer (no key, refused, unreachable)."""


def key_ok(authorization: str | None) -> bool:
    """True for "Bearer <the access key>"; always False when no key is configured."""
    expected = os.environ.get(API_KEY_ENV, "")
    if not expected or not authorization or not authorization.startswith("Bearer "):
        return False
    return hmac.compare_digest(authorization[7:].strip().encode(), expected.encode())


def _maps_key() -> str:
    key = os.environ.get(MAPS_KEY_ENV, "")
    if not key:
        raise MapsError("the map service is not set up on this server")
    return key


def _cached(key: tuple, make):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL_S:
            return hit[1]
    value = make()
    with _cache_lock:
        _cache[key] = (time.time(), value)
        for old in [k for k, (ts, _) in _cache.items() if time.time() - ts > CACHE_TTL_S]:
            del _cache[old]
    return value


def _google_get(url: str, params: dict) -> dict:
    try:
        resp = _session.get(url, params={**params, "key": _maps_key()}, timeout=15)
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        raise MapsError("the map service could not be reached") from e
    if data.get("status") not in ("OK", "ZERO_RESULTS"):
        raise MapsError(f"the map service refused the request ({data.get('status')})")
    return data


def _places(url: str, body: dict, fields: str) -> dict:
    try:
        resp = _session.post(url, json=body, timeout=15, headers={
            "X-Goog-Api-Key": _maps_key(), "X-Goog-FieldMask": fields})
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        raise MapsError("the map service could not be reached") from e
    if resp.status_code >= 400:
        raise MapsError(f"the map service refused the request ({resp.status_code})")
    return data


def geocode(address: str) -> dict | None:
    """A street address to its spot: {label, latitude, longitude, country, exact}, or None if unknown."""
    def find():
        results = _google_get(GEOCODE_URL, {"address": address}).get("results") or []
        if not results:
            return None
        r = results[0]
        where = r["geometry"]["location"]
        country = next((c["short_name"] for c in r.get("address_components", []) if "country" in c["types"]), "")
        return {"label": r.get("formatted_address") or address, "latitude": where["lat"], "longitude": where["lng"],
                "country": country,
                # a building or street spot, not just the middle of a town
                "exact": r["geometry"].get("location_type") in ("ROOFTOP", "RANGE_INTERPOLATED")}
    return _cached(("geocode", " ".join(address.lower().split())), find)


def time_zone(lat: float, lon: float, on: date) -> str:
    stamp = int(datetime(on.year, on.month, on.day, 12, tzinfo=timezone.utc).timestamp())
    data = _cached(("tz", round(lat, 2), round(lon, 2)),
                   lambda: _google_get(TIMEZONE_URL, {"location": f"{lat},{lon}", "timestamp": stamp}))
    return data.get("timeZoneId") or "UTC"


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    a = (math.sin(math.radians(lat2 - lat1) / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def nearest_hospital(lat: float, lon: float) -> dict | None:
    """The closest general hospital (the kind with an emergency room): {name, address, phone, distance_km}.
    Google's plain "hospital" type also covers clinics and specialist centres, so it is only the fallback."""
    def search(types: list[str]) -> list[dict]:
        return _places(NEARBY_URL, {
            "includedPrimaryTypes": types, "maxResultCount": 1, "rankPreference": "DISTANCE",
            "locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lon},
                                               "radius": HOSPITAL_RADIUS_M}}},
            "places.displayName,places.formattedAddress,places.nationalPhoneNumber,places.location").get("places") or []

    def find():
        places = search(["general_hospital"]) or search(["hospital"])
        if not places:
            return None
        p = places[0]
        where = p.get("location") or {}
        return {"name": (p.get("displayName") or {}).get("text"), "address": p.get("formattedAddress"),
                "phone": p.get("nationalPhoneNumber"),
                "distance_km": round(_km(lat, lon, where.get("latitude", lat), where.get("longitude", lon)), 1)}
    return _cached(("hospital", round(lat, 3), round(lon, 3)), find)


def suggest(text: str) -> list[str]:
    """Addresses and places matching what has been typed so far (for the address boxes)."""
    text = " ".join(text.split())[:200]
    if len(text) < 3:
        return []
    data = _cached(("suggest", text.lower()), lambda: _places(AUTOCOMPLETE_URL, {"input": text, "languageCode": "en"},
                                                               "suggestions.placePrediction.text.text"))
    out: list[str] = []
    for s in data.get("suggestions") or []:
        label = ((s.get("placePrediction") or {}).get("text") or {}).get("text")
        if label and label not in out:
            out.append(label)
    return out


def sun_times(lat: float, lon: float, on: date, zone: str) -> tuple[str | None, str | None]:
    """Sunrise and sunset ("06:37", "16:25") in the place's local time: NOAA's solar equations.
    None for a polar day or night."""
    def utc_minutes(rising: bool) -> float | None:
        n = on.timetuple().tm_yday
        g = 2 * math.pi / 365 * (n - 1 + (6 if rising else 18) / 24)  # fractional year at ~sunrise/sunset
        eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                           - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
        decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
                + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
        phi = math.radians(lat)
        cos_ha = (math.cos(math.radians(90.833)) / (math.cos(phi) * math.cos(decl))
                  - math.tan(phi) * math.tan(decl))
        if not -1 <= cos_ha <= 1:
            return None
        ha = math.degrees(math.acos(cos_ha)) * (1 if rising else -1)
        return 720 - 4 * (lon + ha) - eqtime

    def local(minutes: float | None) -> str | None:
        if minutes is None:
            return None
        moment = datetime(on.year, on.month, on.day, tzinfo=timezone.utc) + timedelta(minutes=minutes)
        return moment.astimezone(ZoneInfo(zone)).strftime("%H:%M")

    return local(utc_minutes(True)), local(utc_minutes(False))


def day_weather(lat: float, lon: float, on: date, label: str, zone: str) -> dict | None:
    """The engine's forecast for that date, or None when it is outside the forecast (past, or too far ahead)."""
    from . import report
    from .forecast import run_forecast

    def run():
        loc = Location(name=label, latitude=lat, longitude=lon, timezone=zone)
        return report.to_dict(run_forecast(loc))
    forecast = _cached(("forecast", round(lat, 3), round(lon, 3)), run)
    day = next((d for d in forecast.get("days") or [] if d.get("date") == on.isoformat()), None)
    if day is None:
        return None
    def value(var: str):
        v = (day.get(var) or {}).get("value")
        return None if v is None else round(float(v))
    detail = day.get("detail") or {}
    return {"sky": detail.get("sky"), "high": value("tmax"), "low": value("tmin"), "rain_chance": None if day.get("rain_prob") is None else int(day["rain_prob"]),
            "wind": value("wind"), "gust": value("gust"), "wind_from": detail.get("wind_from"),
            "units": {"temperature": "°F", "wind": "mph"}}


def shoot_day(address: str, on: date) -> dict:
    """The answer to GET /api/callsheet/day."""
    address = " ".join((address or "").split())
    if not address:
        raise ValueError("address is required")
    place = geocode(address)
    if place is None:
        raise ValueError(f'could not find "{address}" on the map')
    lat, lon = place["latitude"], place["longitude"]
    zone = time_zone(lat, lon, on)
    sunrise, sunset = sun_times(lat, lon, on, zone)
    weather = day_weather(lat, lon, on, place["label"], zone)
    return {"place": {**place, "timezone": zone}, "sunrise": sunrise, "sunset": sunset,
            "hospital": nearest_hospital(lat, lon), "weather": weather,
            "weather_note": None if weather else "The forecast reaches 7 days ahead; weather fills in when the day is closer."}
