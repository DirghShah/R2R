"""The one-off that re-pins places stranded by the Google Places outage.

Only the network is faked. The first version of these tests replaced
`geocode.geocode` outright, and so passed while the script crashed on the first
place it sent to Nominatim and filed every Google hit under a second,
country-less copy of its city.
"""
from __future__ import annotations

import httpx
import pytest

# Imported first: it sets DATABASE_URL before any app module binds the engine.
from tests.test_api_flow import client  # noqa: F401

from sqlalchemy import select  # noqa: E402

from app.db import session  # noqa: E402
from app.models import City, Place  # noqa: E402
from scripts import backfill_pins  # noqa: E402
from worker import geocode  # noqa: E402


def _add(name, *, city="Plano", country="USA", **fields):
    db = session()
    try:
        row = None
        if city:
            row = db.scalar(select(City).where(City.name == city, City.country == country))
            if row is None:
                row = City(name=city, country=country)
                db.add(row)
                db.flush()
        p = Place(name=name, category="restaurant", city_id=row.id if row else None, **fields)
        db.add(p)
        db.commit()
        return p.id
    finally:
        db.close()


def _get(pid):
    db = session()
    try:
        return db.get(Place, pid)
    finally:
        db.close()


def _cities():
    db = session()
    try:
        return sorted((c.name, c.country) for c in db.scalars(select(City)))
    finally:
        db.close()


def _run(monkeypatch, *args):
    monkeypatch.setattr(backfill_pins.sys, "argv", ["backfill_pins.py", "--delay", "0", *args])
    assert backfill_pins.main() == 0


def _reply(url, body, status=200):
    return httpx.Response(status, json=body, request=httpx.Request("GET", url))


@pytest.fixture
def google(monkeypatch):
    """Google answers every search with the venue asked for, at one address."""
    monkeypatch.setattr(geocode.settings, "geocoder", "google")
    monkeypatch.setattr(geocode.settings, "google_places_api_key", "k")
    place = {
        "id": "abc", "formattedAddress": "8200 Preston Rd, Plano, TX 75024, USA",
        "location": {"latitude": 33.07, "longitude": -96.79},
        "types": ["restaurant"], "primaryType": "restaurant",
        "addressComponents": [{"shortText": "TX", "types": ["administrative_area_level_1"]}],
        "rating": 4.6, "utcOffsetMinutes": -360, "photos": [{"name": "places/abc/photos/1"}],
    }

    def post(url, json=None, **_):
        name = json["textQuery"].split(",")[0]
        place["displayName"] = {"text": name}
        return _reply(url, {"places": [place]})

    monkeypatch.setattr(geocode.httpx, "post", post)
    monkeypatch.setattr(geocode.httpx, "get", lambda url, **_: _reply(url, place))


@pytest.fixture
def osm(monkeypatch):
    """Google refuses everything; OpenStreetMap returns `hits`."""
    monkeypatch.setattr(geocode.settings, "geocoder", "google")
    monkeypatch.setattr(geocode.settings, "google_places_api_key", "k")
    monkeypatch.setattr(geocode.httpx, "post", lambda url, **_: _reply(url, {}, 403))
    hits = []
    monkeypatch.setattr(geocode.httpx, "get", lambda url, **_: _reply(url, hits))
    return hits


def test_a_google_match_is_written_and_stays_in_its_city(client, google, monkeypatch):
    pid = _add("Uncle Zhou")
    before = _get(pid).city_id
    _run(monkeypatch, "--apply")
    place = _get(pid)
    assert (place.lat, place.lng) == (33.07, -96.79)
    assert place.external_place_id == "gp:abc"
    assert place.photos and place.rating == 4.6
    assert place.utc_offset_minutes == -360, "without it, open-now is wrong"
    assert place.enriched_at is not None, "or opening the place pays for it again"
    assert place.city_id == before
    assert _cities() == [("Plano", "USA")], "a second Plano would split the list"


def test_dry_run_writes_nothing(client, google, monkeypatch):
    pid = _add("Dinette")
    _run(monkeypatch)
    assert _get(pid).lat is None


def test_hand_placed_pins_are_never_touched(client, google, monkeypatch):
    placed = _add("Placed", lat=1.0, lng=2.0, location_source="user")
    cleared = _add("Placed, coords lost", location_source="user")
    _run(monkeypatch, "--apply")
    assert (_get(placed).lat, _get(placed).lng) == (1.0, 2.0)
    assert _get(cleared).lat is None


def test_a_duplicate_venue_gets_the_pin_but_not_the_id(client, google, monkeypatch):
    first, second = _add("Uncle Zhou"), _add("Uncle Zhou Restaurant")
    _run(monkeypatch, "--apply")
    assert _get(first).lat and _get(second).lat
    ids = [_get(first).external_place_id, _get(second).external_place_id]
    assert ids == ["gp:abc", None]


def test_a_dry_run_reports_duplicates_within_the_run(client, google, monkeypatch, capsys):
    _add("Uncle Zhou"), _add("Uncle Zhou Restaurant")
    _run(monkeypatch)
    assert "duplicate venues 1" in capsys.readouterr().out


def test_the_osm_fallback_pins_and_says_so(client, osm, monkeypatch, capsys):
    osm.append({"display_name": "Dinette, Main St, Plano, Texas, USA", "lat": "33.0",
                "lon": "-96.7", "osm_type": "node", "osm_id": 7})
    pid = _add("Dinette")
    _run(monkeypatch, "--apply")
    assert _get(pid).lat == 33.0
    assert "Google is still failing" in capsys.readouterr().out


def test_an_osm_namesake_in_another_town_is_held(client, osm, monkeypatch, capsys):
    osm.append({"display_name": "Dinette, Elm St, Toledo, Ohio, USA", "lat": "41.6",
                "lon": "-83.5", "osm_type": "node", "osm_id": 8})
    pid = _add("Dinette")
    _run(monkeypatch, "--apply")
    assert _get(pid).lat is None
    assert "needs review 1" in capsys.readouterr().out


def test_a_place_with_no_city_is_held(client, google, monkeypatch):
    pid = _add("Merequetengue", city=None)
    _run(monkeypatch, "--apply")
    assert _get(pid).lat is None
