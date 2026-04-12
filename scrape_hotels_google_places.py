#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Tuple
from urllib.parse import urlparse
import random
from requests.exceptions import ReadTimeout, ConnectionError, RequestException

import requests
from ddgs import DDGS
from ddgs.exceptions import DDGSException


GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
PLACE_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"

SEARCH_TYPES = ["hotel", "lodging"]

NEARBY_FIELD_MASK = ",".join([
    "places.id",
    "places.displayName",
    "places.formattedAddress",
    "places.location",
    "places.primaryType",
    "places.types",
    "places.googleMapsUri",
])

DETAILS_FIELD_MASK = ",".join([
    "id",
    "displayName",
    "formattedAddress",
    "location",
    "primaryType",
    "types",
    "googleMapsUri",
    "websiteUri",
    "nationalPhoneNumber",
    "internationalPhoneNumber",
    "priceLevel",
    "rating",
    "userRatingCount",
])

AGGREGATOR_DOMAINS = {
    "booking.com",
    "vrbo.com",
    "zenhotels.com",
    "vio.com",
    "freecancellations.com",
    "letsbookhotel.com",
    "despegar.com"
    "bluepillow.de",
    "bluepillow.com",
    "expedia.com",
    "hotels.com",
    "tripadvisor.com",
    "airbnb.com",
    "trivago.com",
    "hrs.com",
    "agoda.com",
    "kayak.com",
    "google.com",
    "maps.google.com",
    "facebook.com",
    "instagram.com",
    "holidaycheck.com",
    "tui.com",
    "urlaubspiraten.de",
    "travelmyth.com",
    "trip.com",
    "ebookers.com",
    "skyscanner.net",
    "skiresort.info",
    "skiresort.de",
    "bergfex.at",
    "bergfex.com",
    "kitzbueheler-alpen.com",
    "alpen-guide.de",
}

BLOCKED_PATH_KEYWORDS = {
    "booking", "reservation", "reservierung", "checkrates", "deals", "offer", "offers"
}


@dataclass
class Bounds:
    south: float
    west: float
    north: float
    east: float

    @property
    def center(self) -> Tuple[float, float]:
        return ((self.south + self.north) / 2.0, (self.west + self.east) / 2.0)

def address_matches_town(address: str, town: str) -> bool:
    if not address or not town:
        return False

    # Extract just the town name (e.g. "Ladis" from "Ladis, Austria")
    town_name = town.split(",")[0].strip().lower()

    address_norm = address.lower()

    return town_name in address_norm

def call_with_retries(fn, *, max_retries: int = 5, base_delay: float = 1.5, verbose: bool = False, label: str = ""):
    last_error = None

    for attempt in range(max_retries):
        try:
            return fn()
        except (ReadTimeout, ConnectionError) as e:
            last_error = e
        except RequestException as e:
            last_error = e
            # Retry only on likely transient HTTP errors
            msg = str(e).lower()
            if not any(x in msg for x in ["429", "500", "502", "503", "504"]):
                raise

        if attempt < max_retries - 1:
            delay = base_delay * (2 ** attempt) + random.uniform(0, 0.75)
            if verbose:
                prefix = f"{label} " if label else ""
                print(f"{prefix}retry {attempt + 1}/{max_retries} after error: {last_error} (sleep {delay:.1f}s)")
            time.sleep(delay)

    raise last_error

def meters_per_degree_lat() -> float:
    return 111_320.0


def meters_per_degree_lon(lat_deg: float) -> float:
    return 111_320.0 * math.cos(math.radians(lat_deg))


def normalize_domain(url: str) -> str:
    if not url:
        return ""
    try:
        domain = urlparse(url).netloc.lower().strip()
    except Exception:
        return ""
    if domain.startswith("www."):
        domain = domain[4:]
    return domain


def is_aggregator_website(url: str) -> bool:
    if not url:
        return True

    parsed = urlparse(url)
    domain = (parsed.netloc or "").lower().strip()

    if domain.startswith("www."):
        domain = domain[4:]

    if not domain:
        return True

    # domain match
    if any(domain == agg or domain.endswith("." + agg) for agg in AGGREGATOR_DOMAINS):
        return True

    # path-based signals
    path = (parsed.path or "").lower()
    if any(k in path for k in BLOCKED_PATH_KEYWORDS):
        return True

    return False


def normalize_name(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9äöüß]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def geocode_town(api_key: str, town: str) -> Bounds:
    params = {"address": town, "key": api_key}
    resp = requests.get(GEOCODE_URL, params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    status = data.get("status")
    if status != "OK" or not data.get("results"):
        raise RuntimeError(f"Geocoding failed for {town!r}. Status: {status}. Response: {data}")

    result = data["results"][0]
    geometry = result.get("geometry", {})
    bounds = geometry.get("bounds") or geometry.get("viewport")

    if not bounds:
        location = geometry.get("location")
        if not location:
            raise RuntimeError(f"No geometry found for {town!r}: {result}")
        lat = location["lat"]
        lng = location["lng"]
        dlat = 2000 / meters_per_degree_lat()
        dlng = 2000 / meters_per_degree_lon(lat)
        return Bounds(
            south=lat - dlat,
            west=lng - dlng,
            north=lat + dlat,
            east=lng + dlng,
        )

    ne = bounds["northeast"]
    sw = bounds["southwest"]
    return Bounds(
        south=sw["lat"],
        west=sw["lng"],
        north=ne["lat"],
        east=ne["lng"],
    )


def build_grid(bounds: Bounds, radius_m: float, overlap: float) -> List[Tuple[float, float]]:
    if not (0.0 <= overlap < 1.0):
        raise ValueError("overlap must be >= 0 and < 1")

    center_lat, _ = bounds.center

    lat_step_m = 2.0 * radius_m * (1.0 - overlap)
    lon_step_m = 2.0 * radius_m * (1.0 - overlap)

    lat_step_deg = max(lat_step_m / meters_per_degree_lat(), 0.0001)
    lon_step_deg = max(lon_step_m / meters_per_degree_lon(center_lat), 0.0001)

    points: List[Tuple[float, float]] = []
    lat = bounds.south
    while lat <= bounds.north:
        lon = bounds.west
        while lon <= bounds.east:
            points.append((round(lat, 7), round(lon, 7)))
            lon += lon_step_deg
        lat += lat_step_deg

    edge_points = [
        (bounds.south, bounds.west),
        (bounds.south, bounds.east),
        (bounds.north, bounds.west),
        (bounds.north, bounds.east),
        bounds.center,
    ]
    for pt in edge_points:
        rpt = (round(pt[0], 7), round(pt[1], 7))
        if rpt not in points:
            points.append(rpt)

    return points


def nearby_search(
    api_key: str,
    lat: float,
    lon: float,
    radius_m: float,
    included_type: str,
    language: str | None = None,
    region: str | None = None,
    max_results: int = 20,
) -> List[Dict]:
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": NEARBY_FIELD_MASK,
    }

    payload: Dict = {
        "includedTypes": [included_type],
        "maxResultCount": max_results,
        "rankPreference": "DISTANCE",
        "locationRestriction": {
            "circle": {
                "center": {"latitude": lat, "longitude": lon},
                "radius": radius_m,
            }
        },
    }

    if language:
        payload["languageCode"] = language
    if region:
        payload["regionCode"] = region.upper()

    resp = call_with_retries(
    lambda: requests.post(NEARBY_URL, headers=headers, json=payload, timeout=30),
    max_retries=5,
    base_delay=2.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Nearby Search failed for type={included_type} at ({lat}, {lon}) "
            f"with status {resp.status_code}: {resp.text}"
        )

    data = resp.json()
    return data.get("places", [])


def place_details(
    api_key: str,
    place_id: str,
    language: str | None = None,
    region: str | None = None,
) -> Dict:
    headers = {
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": DETAILS_FIELD_MASK,
    }

    params = {}
    if language:
        params["languageCode"] = language
    if region:
        params["regionCode"] = region.upper()

    url = PLACE_DETAILS_URL.format(place_id=place_id)
    resp = call_with_retries(
    lambda: requests.get(url, headers=headers, params=params, timeout=30),
    max_retries=5,
    base_delay=2.0, 
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Place Details failed for {place_id} with status {resp.status_code}: {resp.text}"
        )

    return resp.json()


def official_site_score(name: str, location: str, result: dict) -> int:
    title = (result.get("title") or "").lower()
    body = (result.get("body") or "").lower()
    href = result.get("href") or ""
    domain = normalize_domain(href)

    if not href or is_aggregator_website(href):
        return -1000

    score = 0
    norm_name = normalize_name(name)
    norm_location = normalize_name(location)

    if norm_name and norm_name in normalize_name(title):
        score += 50
    if norm_name and norm_name in normalize_name(body):
        score += 20

    for token in norm_name.split():
        if token and token in domain:
            score += 10

    if norm_location and norm_location in normalize_name(title):
        score += 15
    if norm_location and norm_location in normalize_name(body):
        score += 10

    if any(x in domain for x in ["hotel", "apart", "haus", "pension", "gasthof", "resort", "chalet"]):
        score += 10

    if any(x in href.lower() for x in ["/book", "/booking", "/reservation"]):
        score -= 5

    return score

def find_official_website_via_search(name: str, location: str, max_results: int = 8, verbose: bool = False) -> str:
    queries = [
        f'"{name}" "{location}"',
        f'"{name}"',
        f'{name} {location} hotel',
    ]

    for query in queries:
        candidates = []
        try:
            with DDGS() as ddgs:
                results = list(ddgs.text(query, max_results=max_results))
        except DDGSException:
            results = []
        except Exception as e:
            if verbose:
                print(f"  search fallback error for {query}: {e}")
            results = []

        for result in results:
            href = result.get("href") or ""
            if not href or is_aggregator_website(href):
                continue

            score = official_site_score(name, location, result)
            if score > 0:
                candidates.append((score, href))

        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1]

    return ""


def flatten_nearby(place: Dict) -> Dict[str, str]:
    location = place.get("location", {})
    display_name = place.get("displayName", {})

    return {
        "id": place.get("id", ""),
        "name": display_name.get("text", ""),
        "formatted_address": place.get("formattedAddress", ""),
        "latitude": location.get("latitude", ""),
        "longitude": location.get("longitude", ""),
        "primary_type": place.get("primaryType", ""),
        "types": ",".join(place.get("types", []) or []),
        "google_maps_uri": place.get("googleMapsUri", ""),
        "website_uri": "",
        "website_source": "",
        "website_is_aggregator": "",
        "national_phone_number": "",
        "international_phone_number": "",
        "price_level": "",
        "rating": "",
        "user_rating_count": "",
    }


def merge_details(row: Dict[str, str], details: Dict, town: str, verbose: bool = False) -> Dict[str, str]:
    merged = dict(row)
    location = details.get("location", {})
    display_name = details.get("displayName", {})

    merged["name"] = display_name.get("text", merged["name"])
    merged["formatted_address"] = details.get("formattedAddress", merged["formatted_address"])
    merged["latitude"] = location.get("latitude", merged["latitude"])
    merged["longitude"] = location.get("longitude", merged["longitude"])
    merged["primary_type"] = details.get("primaryType", merged["primary_type"])

    detail_types = details.get("types", [])
    if detail_types:
        merged["types"] = ",".join(detail_types)

    merged["google_maps_uri"] = details.get("googleMapsUri", merged["google_maps_uri"])
    merged["national_phone_number"] = details.get("nationalPhoneNumber", "")
    merged["international_phone_number"] = details.get("internationalPhoneNumber", "")
    merged["price_level"] = details.get("priceLevel", "")
    merged["rating"] = details.get("rating", "")
    merged["user_rating_count"] = details.get("userRatingCount", "")

    places_website = details.get("websiteUri", "") or ""
    if places_website and not is_aggregator_website(places_website):
        merged["website_uri"] = places_website
        merged["website_source"] = "places"
        merged["website_is_aggregator"] = "false"
    else:
        if places_website:
            merged["website_is_aggregator"] = "true"
        fallback_site = find_official_website_via_search(
            name=merged["name"],
            location=merged["formatted_address"] or town,
            verbose=verbose,
        )
        if fallback_site:
            merged["website_uri"] = fallback_site
            merged["website_source"] = "search_fallback"
            merged["website_is_aggregator"] = "false"
            if verbose:
                print(f"  fallback website found: {merged['name']} -> {fallback_site}")
        else:
            merged["website_uri"] = ""
            merged["website_source"] = ""
            merged["website_is_aggregator"] = "true" if places_website else ""

    return merged


def write_csv(rows: Iterable[Dict[str, str]], path: str) -> None:
    
    from pathlib import Path
    rows = list(rows)
    fieldnames = [
        "id",
        "name",
        "formatted_address",
        "latitude",
        "longitude",
        "primary_type",
        "types",
        "google_maps_uri",
        "website_uri",
        "website_source",
        "website_is_aggregator",
        "national_phone_number",
        "international_phone_number",
        "price_level",
        "rating",
        "user_rating_count",
    ]


    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)

    with path_obj.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Scrape hotels in a town via Google Places API.")
    parser.add_argument("--town", required=True, help='Example: "Fiss, Austria"')
    parser.add_argument("--csv", required=True, help="Output CSV file path")
    parser.add_argument("--radius", type=float, default=800.0, help="Search radius in meters per grid point")
    parser.add_argument("--overlap", type=float, default=0.45, help="Grid overlap ratio [0..1)")
    parser.add_argument("--language", default=None, help="Optional languageCode, e.g. en or de")
    parser.add_argument("--region", default=None, help="Optional regionCode, e.g. AT")
    parser.add_argument("--sleep", type=float, default=0.15, help="Sleep between Nearby Search calls")
    parser.add_argument("--details-sleep", type=float, default=0.10, help="Sleep between Place Details calls")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    api_key = os.getenv("GOOGLE_MAPS_API_KEY")
    if not api_key:
        print("Missing GOOGLE_MAPS_API_KEY environment variable.", file=sys.stderr)
        return 1

    if args.radius <= 0 or args.radius > 50_000:
        print("--radius must be > 0 and <= 50000", file=sys.stderr)
        return 1

    bounds = geocode_town(api_key, args.town)
    grid = build_grid(bounds, radius_m=args.radius, overlap=args.overlap)

    if args.verbose:
        print(f"Town: {args.town}")
        print(f"Bounds: south={bounds.south}, west={bounds.west}, north={bounds.north}, east={bounds.east}")
        print(f"Grid points: {len(grid)}")
        print(f"Search types: {', '.join(SEARCH_TYPES)}")

    by_id: Dict[str, Dict[str, str]] = {}
    total_calls = len(grid) * len(SEARCH_TYPES)
    call_num = 0

    for place_type in SEARCH_TYPES:
        for lat, lon in grid:
            call_num += 1
            if args.verbose:
                print(f"[nearby {call_num}/{total_calls}] type={place_type} {lat}, {lon}")

            places = nearby_search(
                api_key=api_key,
                lat=lat,
                lon=lon,
                radius_m=args.radius,
                included_type=place_type,
                language=args.language,
                region=args.region,
                max_results=20,
            )

            for place in places:
                row = flatten_nearby(place)
                place_id = row["id"]
                if not place_id:
                    continue

                if place_id in by_id:
                    existing_types = set(filter(None, by_id[place_id]["types"].split(",")))
                    new_types = set(filter(None, row["types"].split(",")))
                    by_id[place_id]["types"] = ",".join(sorted(existing_types | new_types))
                    if not by_id[place_id]["primary_type"] and row["primary_type"]:
                        by_id[place_id]["primary_type"] = row["primary_type"]
                else:
                    by_id[place_id] = row

            time.sleep(args.sleep)

    place_ids = list(by_id.keys())
    for i, place_id in enumerate(place_ids, start=1):
        if args.verbose:
            print(f"[details {i}/{len(place_ids)}] {place_id}")

        details = place_details(
           api_key=api_key,
           place_id=place_id,
           language=args.language,
           region=args.region,
        )

        merged = merge_details(
        by_id[place_id],
        details,
        town=args.town,
        verbose=args.verbose,
        )

        address = merged.get("formatted_address", "")

        if address_matches_town(address, args.town):
            by_id[place_id] = merged
        else:
            if args.verbose:
                print(f"  filtered out (outside town): {merged.get('name', '')} -> {address}")
            by_id.pop(place_id, None)

        time.sleep(args.details_sleep)

    rows = sorted(
        by_id.values(),
        key=lambda r: ((r["name"] or "").lower(), (r["formatted_address"] or "").lower())
    )

    write_csv(rows, args.csv)
    print(f"Exported {len(rows)} unique properties to {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())