"""Which search hits count as the venue that was asked for.

In a dry run against production, "Rockin Reys" matched "Rex's Bar & Grill" and
"Dinette" matched a road called Dinette Street. City and category alone nearly
cleared the acceptance score, so an unfindable venue was pinned to a neighbour.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from worker import geocode


def _place(name, city="Fort Worth", **kw):
    return SimpleNamespace(**{"name": name, "city": city, "country": "USA", "neighborhood": None,
                              "category": "restaurant", "instagram_handle": None, **kw})


def _hit(name, city="Fort Worth", types=("restaurant", "establishment"), primary="restaurant"):
    return {"id": "x", "displayName": {"text": name}, "types": list(types), "primaryType": primary,
            "formattedAddress": f"1 Main St, {city}, TX, USA",
            "location": {"latitude": 1.0, "longitude": 2.0}}


@pytest.fixture
def search(monkeypatch):
    """Run _google against given hits, accepting without the Details call."""
    monkeypatch.setattr(geocode.settings, "lazy_place_enrichment", True)

    def run(place, *hits, hint=None):
        monkeypatch.setattr(geocode, "_places_text_search", lambda *_: list(hits))
        return geocode._google(place, hint)
    return run


@pytest.mark.parametrize("asked, offered", [
    ("Rockin Reys", "Rex's Bar & Grill"),
    ("Walloons", "Wabi House"),
    ("Nativo", "Nobie's"),
    ("Smoke Grill", "Riverside Grill"),            # share only a generic word
    ("Fort Worth Tacos", "Fort Worth Food Hall"),  # share only the city
])
def test_a_neighbour_is_not_a_match(search, asked, offered):
    assert search(_place(asked), _hit(offered)).lat is None


@pytest.mark.parametrize("asked, offered", [
    ("Yo! Bowl", "Yo! Bowl"),
    ("Matines Cafe", "Matines Café"),
    ("Merequetengue", "El Merequetengue Restaurant"),
    ("Uncle Zhou's", "Uncle Zhou Restaurant"),
    ("Haywire Plano-Legacy West", "Haywire"),
    ("Kung Fu Tee", "Kung Fu Tea"),                # misheard in the audio
    ("Nativo Café y Bodega", "Nativo"),
    ("The Coffee Shop", "Coffee Shop"),            # nothing distinctive to go on
])
def test_the_same_venue_written_differently_still_matches(search, asked, offered):
    assert search(_place(asked), _hit(offered)).lat == 1.0


def test_a_name_in_another_script_is_left_to_the_score(search):
    place = _place("鮨さいとう", city="Tokyo", neighborhood="Roppongi")
    hit = {**_hit("Sushi Saito"), "formattedAddress": "Roppongi, Minato City, Tokyo, Japan"}
    assert search(place, hit).lat == 1.0


def test_a_run_together_handle_is_enough(search):
    place = _place("the bowl spot", instagram_handle="yobowltx")
    assert search(place, _hit("Yo! Bowl")).lat == 1.0


def test_a_road_is_not_a_restaurant(search):
    road = _hit("Dinette Street", types=("route",), primary="route")
    assert search(_place("Dinette"), road).lat is None


def test_the_right_venue_wins_behind_a_wrong_one(search):
    got = search(_place("Dinette"), _hit("Rex's Bar & Grill"), _hit("Dinette"))
    assert got.name == "Dinette"


def test_a_street_address_outranks_the_name(search):
    assert search(_place("El Patio"), _hit("Casa Rosa"), hint="1 Main St").lat == 1.0


def _osm(monkeypatch, *hits):
    asked = []

    def get(url, params=None, **_):
        asked.append(params["q"])
        return httpx.Response(200, json=list(hits), request=httpx.Request("GET", url))
    monkeypatch.setattr(geocode.httpx, "get", get)
    return asked


def test_nominatim_ignores_roads_and_other_towns(monkeypatch):
    asked = _osm(monkeypatch, {"class": "highway", "display_name": "Dinette Street, Fort Worth",
                               "lat": "1", "lon": "2"})
    assert geocode._nominatim(_place("Dinette")).lat is None
    assert all("Fort Worth" in q for q in asked), "a namesake elsewhere is a wrong pin"


def test_nominatim_still_pins_the_venue(monkeypatch):
    _osm(monkeypatch, {"class": "amenity", "display_name": "Dinette, Main St, Fort Worth",
                       "lat": "1", "lon": "2"})
    assert geocode._nominatim(_place("Dinette")).lat == 1.0
