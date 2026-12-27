#!/usr/bin/env python3
"""Re-geocode places that were saved while Google Places was returning 403.

During the October outage every `places:searchText` call failed, so the
pipeline saved each place with `lat` NULL. Those rows are real — they carry
the name, the tips and the reel they came from — but they are invisible on the
map, and nothing re-tries them: geocoding happens once, during analysis.

Dry run unless you pass --apply:

    python3 scripts/backfill_pins.py                     # list, write nothing
    python3 scripts/backfill_pins.py --limit 5 --apply   # try a few first
    python3 scripts/backfill_pins.py --apply             # the rest

A dry run writes nothing but still makes the lookups, so with Google
configured it is billed like the real thing.

What it deliberately will not write:

- A pin somebody placed by hand (`location_source == "user"`).
- A match it can't corroborate: no city on file, or an OpenStreetMap hit whose
  address isn't in that city (its last-resort query is name + country, which
  finds a namesake anywhere). Reported as "review"; a missing pin is better
  than one in the wrong town.
- An `external_place_id` another row already holds. The pin is written, the id
  isn't, and the pair is reported: merging two venues is a separate decision.

It never changes a place's city. That is what the lists are grouped by.
"""

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.config import settings  # noqa: E402
from app.db import session  # noqa: E402
from app.models import Place, UserPlace  # noqa: E402
from worker import geocode  # noqa: E402


def unpinned(db, limit=None):
    """Places with no coordinates that nobody has placed by hand."""
    q = (
        select(Place)
        .where(Place.lat.is_(None))
        .where((Place.location_source.is_(None)) | (Place.location_source != "user"))
        .order_by(Place.name, Place.id)
    )
    if limit:
        q = q.limit(limit)
    return list(db.scalars(q))


def lookup_input(db, place: Place) -> SimpleNamespace:
    """The fields the geocoder reads off an extracted place, from what we kept.

    The neighborhood was never stored. The country has to come from the city
    row: the geocoder echoes it back, and it sharpens the query.
    """
    handle = db.scalar(
        select(UserPlace.instagram_handle).where(
            UserPlace.place_id == place.id, UserPlace.instagram_handle.is_not(None)
        ).limit(1)
    )
    return SimpleNamespace(
        name=place.name, category=place.category, neighborhood=None,
        city=place.city.name if place.city else None,
        country=place.city.country if place.city else None,
        instagram_handle=handle,
    )


def reason_to_hold(place: Place, geo) -> str | None:
    """Why this match shouldn't be written unseen, or None if it's sound."""
    if place.city is None:
        return "no city on file to check it against"
    if (geo.external_place_id or "").startswith("osm:"):
        want = geocode.normalize_city(place.city.name, geo.region)
        parts = {geocode.normalize_city(part, geo.region)
                 for part in (geo.address or "").split(",")}
        if want not in parts:
            return f"address is not in {place.city.name}"
    return None


def write(place: Place, geo, take_id: bool) -> None:
    now = datetime.now(timezone.utc)
    place.lat, place.lng, place.address = geo.lat, geo.lng, geo.address
    place.region = geo.region or geocode.region_from_address(geo.address)
    place.rating = geo.rating
    place.review_count = geo.review_count
    place.price_level = geo.price_level
    place.photos = geo.photos or None
    place.hours = geo.hours
    place.utc_offset_minutes = geo.utc_offset_minutes
    place.phone = geo.phone
    place.business_status = geo.business_status
    place.google_maps_url = geo.google_maps_url
    place.last_verified_at = now
    if geo.enriched:
        place.enriched_at = now
    if take_id:
        place.external_place_id = geo.external_place_id


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="write the results (default: dry run)")
    ap.add_argument("--limit", type=int, help="only process this many places")
    ap.add_argument("--delay", type=float, default=1.1,
                    help="seconds between places, to stay polite to Nominatim (1.1)")
    args = ap.parse_args()

    db = session()
    try:
        rows = unpinned(db, args.limit)
        if not rows:
            print("Nothing to do — every place has coordinates.")
            return 0

        google = settings.geocoder == "google" and bool(settings.google_places_api_key)
        print(f"{len(rows)} place(s) without coordinates"
              f"{'' if args.apply else '  [DRY RUN — nothing will be written]'}")
        if google:
            print(f"Google lookups: roughly ${len(rows) * settings.google_cost_per_place:.2f}")
        print()

        pinned = missing = held = duplicates = from_osm = 0
        claimed: dict[str, str] = {}  # ids taken earlier in this run, so a dry run sees them too
        for i, place in enumerate(rows, 1):
            if i > 1:
                time.sleep(args.delay)
            where = place.city.name if place.city else "no city"
            geo = geocode.geocode(lookup_input(db, place))
            if geo.lat is None:
                missing += 1
                print(f"  {i:>3}. not found  {place.name} ({where})")
                continue

            source = "osm" if (geo.external_place_id or "").startswith("osm:") else "google"
            found = f"{place.name} ({where}) -> [{source}] {geo.name}, {geo.address}"
            why = reason_to_hold(place, geo)
            if why:
                held += 1
                print(f"  {i:>3}. review     {found}  ({why})")
                continue

            twin = claimed.get(geo.external_place_id) or db.scalar(
                select(Place.name).where(
                    Place.external_place_id == geo.external_place_id, Place.id != place.id)
            )
            pinned += 1
            from_osm += source == "osm"
            duplicates += bool(twin)
            print(f"  {i:>3}. pin        {found}"
                  f"{f'  (same venue as {twin!r})' if twin else ''}")
            claimed.setdefault(geo.external_place_id, place.name)
            if args.apply:
                write(place, geo, take_id=not twin)
                db.commit()

        print(f"\npinned {pinned}, needs review {held}, not found {missing}, "
              f"duplicate venues {duplicates}")
        if google and from_osm:
            print(f"{from_osm} came from OpenStreetMap, so no photos. If that is most of "
                  "them, Google is still failing: fix the key before using --apply.")
        if not args.apply and pinned:
            print("Dry run — nothing written. Re-run with --apply.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
