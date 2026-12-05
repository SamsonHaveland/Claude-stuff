"""Callsheet Engine's shoot-day lookup: access key, Google answers (faked), sun times and the forecast."""

import json
import threading
import urllib.error
import urllib.request
from datetime import date

import pytest

from weather_engine import auth, callsheet
from weather_engine.server import make_server

KEY = "test-callsheet-key"


@pytest.fixture
def google(monkeypatch):
    """Fake Google: one address, a time zone, and a general hospital nearby."""
    monkeypatch.setenv(callsheet.MAPS_KEY_ENV, "fake-maps-key")
    monkeypatch.setattr(callsheet, "_cache", {})
    calls = []

    def google_get(url, params):
        calls.append(url)
        if url == callsheet.GEOCODE_URL:
            if "Nowhere" in params["address"]:
                return {"status": "ZERO_RESULTS", "results": []}
            return {"status": "OK", "results": [{
                "formatted_address": "100 Test St, Denver, CO 80202, USA",
                "geometry": {"location": {"lat": 39.74, "lng": -104.99}, "location_type": "ROOFTOP"},
                "address_components": [{"short_name": "US", "types": ["country", "political"]}]}]}
        if url == callsheet.TIMEZONE_URL:
            return {"status": "OK", "timeZoneId": "America/Denver"}
        raise AssertionError(url)

    def places(url, body, fields):
        calls.append(url)
        if url == callsheet.AUTOCOMPLETE_URL:
            return {"suggestions": [{"placePrediction": {"text": {"text": "100 Test St, Denver, CO, USA"}}},
                                    {"placePrediction": {"text": {"text": "100 Test St, Denver, CO, USA"}}}]}
        assert body["includedPrimaryTypes"] == ["general_hospital"]
        return {"places": [{"displayName": {"text": "Test General Hospital"}, "formattedAddress": "1 Care Way, Denver",
                            "nationalPhoneNumber": "(303) 555-0100", "location": {"latitude": 39.75, "longitude": -104.99}}]}

    monkeypatch.setattr(callsheet, "_google_get", google_get)
    monkeypatch.setattr(callsheet, "_places", places)
    return calls


def test_sun_times_match_a_published_almanac():
    # Las Vegas, 6 Dec 2026: sunrise 6:37 AM, sunset 4:25 PM (PST)
    rise, set_ = callsheet.sun_times(36.17, -115.14, date(2026, 12, 6), "America/Los_Angeles")
    assert rise in ("06:36", "06:37", "06:38") and set_ in ("16:24", "16:25", "16:26")


def test_sun_times_none_in_polar_night():
    assert callsheet.sun_times(78.2, 15.6, date(2026, 12, 21), "Arctic/Longyearbyen") == (None, None)


def test_key_ok():
    assert not callsheet.key_ok("Bearer anything")  # no key configured: nothing gets in


def test_shoot_day_inside_the_forecast(fake_api, google):
    from conftest import TODAY

    out = callsheet.shoot_day("100 Test St, Denver", TODAY)
    assert out["place"]["exact"] and out["place"]["country"] == "US" and out["place"]["timezone"] == "America/Denver"
    assert out["sunrise"] and out["sunset"]
    assert out["hospital"] == {"name": "Test General Hospital", "address": "1 Care Way, Denver",
                               "phone": "(303) 555-0100", "distance_km": 1.1}
    w = out["weather"]
    assert w["high"] > w["low"] and w["wind"] is not None and w["units"] == {"temperature": "°F", "wind": "mph"}
    assert out["weather_note"] is None


def test_shoot_day_beyond_the_forecast_still_has_sun_and_hospital(fake_api, google):
    out = callsheet.shoot_day("100 Test St, Denver", date(2027, 6, 1))
    assert out["weather"] is None and "7 days" in out["weather_note"]
    assert out["sunrise"].startswith("05:") and out["hospital"]["name"]


def test_unknown_address(fake_api, google):
    with pytest.raises(ValueError, match="could not find"):
        callsheet.shoot_day("Nowhere Lane", date(2027, 6, 1))


def test_suggest(google):
    assert callsheet.suggest("10") == []  # too short: no request
    assert callsheet.suggest("100 Test") == ["100 Test St, Denver, CO, USA"]


def test_no_maps_key(monkeypatch):
    monkeypatch.delenv(callsheet.MAPS_KEY_ENV, raising=False)
    with pytest.raises(callsheet.MapsError):
        callsheet._maps_key()


@pytest.fixture
def server(fake_api, google, monkeypatch):
    monkeypatch.setenv("WEATHER_ENGINE_PASSWORD", "correct horse")
    monkeypatch.setenv(callsheet.API_KEY_ENV, KEY)
    monkeypatch.setattr(auth, "FAILED_LOGIN_DELAY_S", 0)
    srv = make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def call(url, key=None):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_access_key_opens_only_the_callsheet_routes(server):
    day = "/api/callsheet/day?address=100%20Test%20St&date=2027-06-01"
    assert call(server + day)[0] == 401
    assert call(server + day, "wrong")[0] == 401
    status, body = call(server + day, KEY)
    assert status == 200 and body["hospital"]["name"] == "Test General Hospital"
    assert call(server + "/api/callsheet/suggest?q=100%20Test", KEY)[1]["suggestions"]
    assert call(server + "/api/forecast?place=Denver,%20CO", KEY)[0] == 401  # the key is not a login


def test_bad_date(server):
    status, body = call(server + "/api/callsheet/day?address=x&date=tomorrow", KEY)
    assert status == 400 and "date" in body["error"]
