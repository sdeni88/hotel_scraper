#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import requests
from ddgs import DDGS
from ddgs.exceptions import DDGSException
from dotenv import load_dotenv
from requests.exceptions import ConnectionError, ReadTimeout, RequestException

from hotel_store import atomic_file, read_csv
from hotel_store import write_csv as export_rows
from hotel_web import directory_rows

GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
PLACE_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"

SEARCH_TYPES = ["hotel", "lodging"]

NEARBY_FIELD_MASK = ",".join(
    [
        "places.id",
        "places.displayName",
        "places.formattedAddress",
        "places.location",
        "places.primaryType",
        "places.types",
        "places.googleMapsUri",
    ]
)

DETAILS_FIELD_MASK = ",".join(
    [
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
    ]
)

AGGREGATOR_DOMAINS = {
    "booking.com",
    "vrbo.com",
    "zenhotels.com",
    "vio.com",
    "freecancellations.com",
    "letsbookhotel.com",
    "despegar.com",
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


@dataclass
class Bounds:
    south: float
    west: float
    north: float
    east: float

    @property
    def center(self) -> tuple[float, float]:
        return ((self.south + self.north) / 2.0, (self.west + self.east) / 2.0)


def address_matches_town(address: str, town: str) -> bool:
    if not address or not town:
        return False

    name = town.split(",")[0].strip().casefold()
    return bool(name) and any(
        re.sub(r"^(?:[a-z]{1,3}-)?\d{3,6}\s+", "", part.strip().casefold()) == name
        for part in address.split(",")
    )


class RequestBudget:
    def __init__(self, maximum):
        self.maximum = maximum
        self.used = 0

    def request(self, fn):
        if self.used >= self.maximum:
            raise RuntimeError(
                "Google request limit reached. Resume with --resume after checking coverage."
            )
        self.used += 1
        return fn()


def call_with_retries(
    fn, *, max_retries: int = 5, base_delay: float = 1.5, verbose: bool = False, label: str = ""
):
    last_error = None

    for attempt in range(max_retries):
        try:
            response = fn()
            if response.status_code in {429, 500, 502, 503, 504}:
                response.raise_for_status()
            return response
        except (ReadTimeout, ConnectionError) as e:
            last_error = e
        except RequestException as e:
            last_error = e
            # Retry only on likely transient HTTP errors
            msg = str(e).lower()
            if not any(x in msg for x in ["429", "500", "502", "503", "504"]):
                raise

        if attempt < max_retries - 1:
            delay = base_delay * (2**attempt) + random.uniform(0, 0.75)
            if verbose:
                prefix = f"{label} " if label else ""
                print(
                    f"{prefix}retry {attempt + 1}/{max_retries} after error: {last_error} (sleep {delay:.1f}s)"
                )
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
    domain = domain.removeprefix("www.")
    return domain


def is_aggregator_website(url: str) -> bool:
    if not url:
        return True

    parsed = urlparse(url)
    domain = (parsed.netloc or "").lower().strip()

    domain = domain.removeprefix("www.")

    if not domain or parsed.scheme not in ("http", "https"):
        return True

    # domain match
    if any(domain == agg or domain.endswith("." + agg) for agg in AGGREGATOR_DOMAINS):
        return True

    return False


def normalize_name(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9äöüß]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def geocode_town(api_key: str, town: str, budget=None) -> Bounds:
    params = {"address": town, "key": api_key}

    def get():
        return requests.get(GEOCODE_URL, params=params, timeout=30)

    try:
        resp = call_with_retries(lambda: budget.request(get) if budget else get())
        resp.raise_for_status()
    except RequestException:
        raise RuntimeError("Geocoding request failed") from None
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


def build_grid(bounds: Bounds, radius_m: float, overlap: float) -> list[tuple[float, float]]:
    if not (0.0 <= overlap < 1.0):
        raise ValueError("overlap must be >= 0 and < 1")

    center_lat, _ = bounds.center

    lat_step_m = 2.0 * radius_m * (1.0 - overlap)
    lon_step_m = 2.0 * radius_m * (1.0 - overlap)

    lat_step_deg = max(lat_step_m / meters_per_degree_lat(), 0.0001)
    lon_step_deg = max(lon_step_m / meters_per_degree_lon(center_lat), 0.0001)

    if (1 + (bounds.north - bounds.south) / lat_step_deg) * (
        1 + (bounds.east - bounds.west) / lon_step_deg
    ) > 50000:
        raise ValueError("Grid too large. Reduce overlap or increase the search radius.")
    points: list[tuple[float, float]] = []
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
    budget=None,
) -> list[dict]:
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": NEARBY_FIELD_MASK,
    }

    payload: dict = {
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

    def request():
        return requests.post(NEARBY_URL, headers=headers, json=payload, timeout=30)

    resp = call_with_retries(
        lambda: budget.request(request) if budget else request(), base_delay=2.0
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
    budget=None,
) -> dict:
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

    def request():
        return requests.get(url, headers=headers, params=params, timeout=30)

    resp = call_with_retries(
        lambda: budget.request(request) if budget else request(), base_delay=2.0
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

    if any(
        x in domain for x in ["hotel", "apart", "haus", "pension", "gasthof", "resort", "chalet"]
    ):
        score += 10

    if any(x in href.lower() for x in ["/book", "/booking", "/reservation"]):
        score -= 5

    return score


def find_official_website_via_search(
    name: str, location: str, max_results: int = 8, verbose: bool = False
) -> str:
    queries = [
        f'"{name}" "{location}"',
        f'"{name}"',
        f"{name} {location} hotel",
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
            if score >= 50:
                candidates.append((score, href))

        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1]

    return ""


def flatten_nearby(place: dict) -> dict[str, str]:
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


def merge_details(
    row: dict[str, str], details: dict, town: str, verbose: bool = False, search=True
) -> dict[str, str]:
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
        fallback_site = search and find_official_website_via_search(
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


def subdivisions(lat, lon, radius):
    # Four child circles cover the parent, including the edge diagonals.
    for y in (-1, 1):
        for x in (-1, 1):
            yield (
                round(lat + y * radius / 2 / meters_per_degree_lat(), 7),
                round(lon + x * radius / 2 / meters_per_degree_lon(lat), 7),
                round(radius / math.sqrt(2), 3),
            )


def discover(args):
    out = Path(args.csv)
    cache_file = out.with_suffix(out.suffix + ".checkpoint.json")
    key = [
        args.town,
        args.region,
        args.language,
        args.radius,
        args.overlap,
        args.min_radius,
        args.max_depth,
        args.directory,
        args.seed_csv,
        args.no_places,
    ]
    cache = {"key": key, "nearby": {}, "details": {}}
    if args.resume:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
        if cache["key"] != key:
            raise ValueError("The checkpoint is for another search")

    def checkpoint():
        with atomic_file(cache_file) as f:
            json.dump(cache, f)

    if not args.resume and cache_file.exists():
        raise ValueError("Use --resume or choose a new output file for a fresh search")
    if out.exists() and not args.resume:
        raise ValueError("Use a new discovery CSV to avoid overwriting existing data")
    if out.exists():
        with out.open(encoding="utf-8-sig") as f:
            if "draft_status" in next(csv.reader(f), []):
                raise ValueError("Cannot overwrite a tracker")
    budget = RequestBudget(args.max_calls)
    api_key = os.getenv("GOOGLE_MAPS_API_KEY")
    places = {}
    seeds = []
    saturated = 0
    if not args.no_places:
        if not api_key:
            raise ValueError("Missing GOOGLE_MAPS_API_KEY")
        if "bounds" not in cache:
            cache["bounds"] = vars(geocode_town(api_key, args.town, budget))
            checkpoint()
        grid = build_grid(Bounds(**cache["bounds"]), args.radius, args.overlap)
        if args.verbose:
            print(f"{len(grid)} grid points, {len(SEARCH_TYPES) * len(grid)} base searches")
        queue = deque(
            (kind, lat, lng, args.radius, 0) for lat, lng in grid for kind in SEARCH_TYPES
        )
        visited = set()
        while queue:
            kind, lat, lng, radius, depth = queue.popleft()
            cell = f"{kind}/{lat}/{lng}/{radius}"
            if cell in visited:
                continue
            visited.add(cell)
            if cell not in cache["nearby"]:
                cache["nearby"][cell] = nearby_search(
                    api_key, lat, lng, radius, kind, args.language, args.region, budget=budget
                )
                checkpoint()
                time.sleep(args.sleep)
            results = cache["nearby"][cell]
            if len(results) >= 20:
                if depth < args.max_depth and radius / math.sqrt(2) >= args.min_radius:
                    queue.extend(
                        (kind, y, x, r, depth + 1) for y, x, r in subdivisions(lat, lng, radius)
                    )
                else:
                    saturated += 1
            for place in results:
                if place.get("id"):
                    places.setdefault(place["id"], flatten_nearby(place))
    for url in args.directory:
        directory = list(directory_rows(url))
        print(f"Directory provided {len(directory)} structured listings")
        seeds.extend(directory)
    for path in args.seed_csv:
        seeds.extend(read_csv(path))
    if args.no_places and not seeds:
        raise ValueError("No directory records. Provide structured listings or --seed-csv.")
    searches = 0
    rows = []
    for row in [*places.values(), *seeds]:
        pid = row.get("id", "")
        from_places = pid in places and row is places[pid]
        if from_places and pid in cache["details"]:
            merged = cache["details"][pid]
        else:
            if from_places:
                details = place_details(api_key, pid, args.language, args.region, budget=budget)
                time.sleep(args.details_sleep)
            else:
                source = row
                row = flatten_nearby({})
                row.update({k: source[k] for k in row if k in source})
                row["source_url"] = source.get("source_url", "")
                details = {"websiteUri": row.get("website_uri")}
            address = details.get("formattedAddress") or row["formatted_address"]
            if not address_matches_town(address, args.town):
                merged = {}
            else:
                search = (
                    is_aggregator_website(details.get("websiteUri", ""))
                    and searches < args.max_searches
                )
                searches += int(search)
                merged = merge_details(row, details, args.town, args.verbose, search=search)
                if not from_places and merged["website_source"] == "places":
                    merged["website_source"] = "directory"
            if from_places:
                cache["details"][pid] = merged
                checkpoint()
        if merged:
            rows.append(merged)
    rows.sort(key=lambda r: (r["name"].casefold(), r["formatted_address"]))
    export_rows(out, rows, flatten_nearby({}).keys())
    print(
        f"{len(rows)} listings, {budget.used} Google calls, {searches} site lookups, "
        f"{saturated} cells still at the result cap"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Discover hotels and resume bounded searches.")
    parser.add_argument("--town", required=True)
    parser.add_argument("--csv", required=True)
    parser.add_argument("--radius", type=float, default=800.0)
    parser.add_argument("--overlap", type=float, default=0.45)
    parser.add_argument("--language")
    parser.add_argument("--region")
    parser.add_argument("--sleep", type=float, default=0.15)
    parser.add_argument("--details-sleep", type=float, default=0.10)
    parser.add_argument("--max-calls", type=int, default=400)
    parser.add_argument("--max-searches", type=int, default=50)
    parser.add_argument("--max-depth", type=int, default=2)
    parser.add_argument("--min-radius", type=float, default=150)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--directory", action="append", default=[])
    parser.add_argument("--seed-csv", action="append", default=[])
    parser.add_argument("--no-places", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    if not (
        0 < args.radius <= 50000
        and args.min_radius > 0
        and 0 <= args.max_depth <= 6
        and min(args.max_searches, args.max_calls) >= 0
    ):
        parser.error("Invalid radius, depth or budget")
    load_dotenv()
    try:
        discover(args)
    except (RuntimeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
