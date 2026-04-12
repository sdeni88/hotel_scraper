#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Tuple

import requests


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


@dataclass
class Bounds:
    south: float
    west: float
    north: float
    east: float

    @property
    def center(self) -> Tuple[float, float]:
        return ((self.south + self.north) / 2.0, (self.west + self.east) / 2.0)


def meters_per_degree_lat() -> float:
    return 111_320.0


def meters_per_degree_lon(lat_deg: float) -> float:
    return 111_320.0 * math.cos(math.radians(lat_deg))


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

    resp = requests.post(NEARBY_URL, headers=headers, json=payload, timeout=30)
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
    resp = requests.get(url, headers=headers, params=params, timeout=30)
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Place Details failed for {place_id} with status {resp.status_code}: {resp.text}"
        )

    return resp.json()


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
        "national_phone_number": "",
        "international_phone_number": "",
        "price_level": "",
        "rating": "",
        "user_rating_count": "",
        "email": "",
    }


def merge_details(row: Dict[str, str], details: Dict) -> Dict[str, str]:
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
    merged["website_uri"] = details.get("websiteUri", "")
    merged["national_phone_number"] = details.get("nationalPhoneNumber", "")
    merged["international_phone_number"] = details.get("internationalPhoneNumber", "")
    merged["price_level"] = details.get("priceLevel", "")
    merged["rating"] = details.get("rating", "")
    merged["user_rating_count"] = details.get("userRatingCount", "")
    merged["email"] = ""

    return merged


def write_csv(rows: Iterable[Dict[str, str]], path: str) -> None:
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
        "national_phone_number",
        "international_phone_number",
        "price_level",
        "rating",
        "user_rating_count",
        "email",
    ]

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser()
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
                if place_id:
                    if place_id in by_id:
                        existing_types = set(filter(None, by_id[place_id]["types"].split(",")))
                        new_types = set(filter(None, row["types"].split(",")))
                        combined_types = sorted(existing_types | new_types)
                        by_id[place_id]["types"] = ",".join(combined_types)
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
        by_id[place_id] = merge_details(by_id[place_id], details)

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