#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from hotel_store import write_csv

COMMON_HOTEL_WORDS = {
    "hotel",
    "garni",
    "apart",
    "aparthotel",
    "appartement",
    "appartements",
    "apartments",
    "pension",
    "gasthof",
    "resort",
    "chalets",
    "chalet",
    "haus",
    "inn",
    "the",
    "and",
    "und",
    "gmbh",
    "kg",
    "og",
    "gesmbh",
}

TOWN_STOPWORDS = {
    "fiss",
    "serfaus",
    "ladis",
    "tirol",
    "austria",
    "oesterreich",
    "österreich",
}

OUTPUT_FIELDS = [
    "canonical_name",
    "website_uri",
    "website_domain",
    "website_source",
    "source_url",
    "email",
    "email_confidence",
    "email_source",
    "national_phone_number",
    "international_phone_number",
    "formatted_address",
    "latitude",
    "longitude",
    "rating",
    "user_rating_count",
    "price_level",
    "primary_type",
    "types",
    "google_maps_uri",
    "source_count",
    "merged_place_ids",
    "merged_names",
    "merged_row_indices",
]


@dataclass
class DSU:
    parent: list[int]
    rank: list[int]

    @classmethod
    def create(cls, n: int) -> DSU:
        return cls(parent=list(range(n)), rank=[0] * n)

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            self.parent[ra] = rb
        elif self.rank[ra] > self.rank[rb]:
            self.parent[rb] = ra
        else:
            self.parent[rb] = ra
            self.rank[ra] += 1


def load_csv_with_fallback(path: Path) -> list[dict[str, str]]:
    encodings = ["utf-8-sig", "cp1252", "latin1"]
    for enc in encodings:
        try:
            with path.open("r", newline="", encoding=enc) as f:
                return list(csv.DictReader(f))
        except UnicodeDecodeError:
            continue
    raise RuntimeError(f"Could not read CSV with supported encodings: {path}")


def strip_accents(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def normalize_domain(url: str) -> str:
    if not url:
        return ""
    try:
        domain = urlparse(url).netloc.lower().strip()
    except Exception:
        return ""
    domain = domain.removeprefix("www.")
    return domain


def normalize_phone(phone: str) -> str:
    if not phone:
        return ""
    digits = re.sub(r"[^\d+]", "", phone)
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    return digits


def normalize_address(address: str) -> str:
    if not address:
        return ""
    text = strip_accents(address.lower())
    text = text.replace(",", " ")
    text = re.sub(r"\bstrasse\b", "str", text)
    text = re.sub(r"\bstraße\b", "str", text)
    text = re.sub(r"\broad\b", "rd", text)
    text = re.sub(r"\bstreet\b", "st", text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = normalize_whitespace(text)
    return text


def tokenize_name(name: str) -> list[str]:
    text = strip_accents((name or "").lower())
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    tokens = [t for t in normalize_whitespace(text).split(" ") if t]
    tokens = [t for t in tokens if t not in COMMON_HOTEL_WORDS and t not in TOWN_STOPWORDS]
    return tokens


def normalize_name(name: str) -> str:
    return " ".join(tokenize_name(name))


def jaccard_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def safe_float(value: str) -> float:
    try:
        return float(str(value).replace(",", "."))
    except Exception:
        return -1.0


def safe_int(value: str) -> int:
    try:
        return int(str(value))
    except Exception:
        return -1


def row_score(row: dict[str, str]) -> int:
    score = 0
    if row.get("website_uri"):
        score += 30 if row.get("website_source") == "places" else 15
    if row.get("national_phone_number") or row.get("international_phone_number"):
        score += 20
    if row.get("formatted_address"):
        score += 15
    if row.get("rating"):
        score += 10
    if row.get("price_level"):
        score += 5
    if row.get("google_maps_uri"):
        score += 5
    score += min(len(row.get("formatted_address", "")), 80) // 10
    score += min(len(row.get("name", "")), 80) // 15
    return score


def best_nonempty(*values: str) -> str:
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def merge_rows(group_rows: list[dict[str, str]], row_indices: list[int]) -> dict[str, str]:
    master = max(group_rows, key=row_score)
    merged = dict(master)

    def best_rating(rows: list[dict[str, str]]) -> tuple[str, str]:
        best = None
        best_count = -1
        for r in rows:
            rating = r.get("rating", "")
            count = safe_int(r.get("user_rating_count", ""))
            if rating and count > best_count:
                best = r
                best_count = count
        if best:
            return best.get("rating", ""), best.get("user_rating_count", "")
        return "", ""

    rating, rating_count = best_rating(group_rows)

    merged["canonical_name"] = best_nonempty(
        master.get("name", ""),
        *[r.get("name", "") for r in group_rows],
    )
    merged["website_uri"] = best_nonempty(
        master.get("website_uri", ""),
        *[r.get("website_uri", "") for r in group_rows],
    )
    provider = next(
        (r for r in group_rows if r.get("website_uri") == merged["website_uri"]), master
    )
    merged["website_source"] = provider.get("website_source", "")
    merged["source_url"] = provider.get("source_url", "")
    merged["website_domain"] = normalize_domain(merged["website_uri"])
    merged["email"] = best_nonempty(
        master.get("email", ""),
        *[r.get("email", "") for r in group_rows],
    )
    merged["national_phone_number"] = best_nonempty(
        master.get("national_phone_number", ""),
        *[r.get("national_phone_number", "") for r in group_rows],
    )
    merged["international_phone_number"] = best_nonempty(
        master.get("international_phone_number", ""),
        *[r.get("international_phone_number", "") for r in group_rows],
    )
    merged["formatted_address"] = best_nonempty(
        master.get("formatted_address", ""),
        *[r.get("formatted_address", "") for r in group_rows],
    )
    merged["latitude"] = best_nonempty(
        master.get("latitude", ""),
        *[r.get("latitude", "") for r in group_rows],
    )
    merged["longitude"] = best_nonempty(
        master.get("longitude", ""),
        *[r.get("longitude", "") for r in group_rows],
    )
    merged["rating"] = rating
    merged["user_rating_count"] = rating_count
    merged["price_level"] = best_nonempty(
        master.get("price_level", ""),
        *[r.get("price_level", "") for r in group_rows],
    )
    merged["primary_type"] = best_nonempty(
        master.get("primary_type", ""),
        *[r.get("primary_type", "") for r in group_rows],
    )
    merged["types"] = ",".join(
        sorted(
            {
                t.strip()
                for r in group_rows
                for t in (r.get("types", "") or "").split(",")
                if t.strip()
            }
        )
    )
    merged["google_maps_uri"] = best_nonempty(
        master.get("google_maps_uri", ""),
        *[r.get("google_maps_uri", "") for r in group_rows],
    )

    merged["source_count"] = str(len(group_rows))
    merged["merged_place_ids"] = ",".join(
        sorted({str(r.get("id", "")).strip() for r in group_rows if str(r.get("id", "")).strip()})
    )
    merged["merged_names"] = " | ".join(
        sorted(
            {str(r.get("name", "")).strip() for r in group_rows if str(r.get("name", "")).strip()}
        )
    )
    merged["merged_row_indices"] = ",".join(str(i) for i in sorted(row_indices))

    return {field: merged.get(field, "") for field in OUTPUT_FIELDS}


def should_merge(a: dict, b: dict, town_norm: str) -> bool:
    if a.get("id") and a["id"] == b.get("id"):
        return True
    # An operator can have several properties at the same or different addresses.
    address = normalize_address(a.get("formatted_address", ""))
    if not address or address != normalize_address(b.get("formatted_address", "")):
        return False
    left, right = tokenize_name(a.get("name", "")), tokenize_name(b.get("name", ""))
    if not left or not right:
        return False
    if left == right:
        return True
    domain = normalize_domain(a.get("website_uri", ""))
    shared = domain and domain == normalize_domain(b.get("website_uri", ""))
    return bool(shared and jaccard_similarity(set(left), set(right)) >= 0.8)


def normalize_rows(rows, town, verbose=False):
    dsu = DSU.create(len(rows))
    addresses = {}
    ids = {}
    for i, row in enumerate(rows):
        if row.get("id"):
            dsu.union(i, ids.setdefault(row["id"], i))
        address = normalize_address(row.get("formatted_address", ""))
        if address:
            candidates = addresses.setdefault(address, [])
            for j in candidates:
                if should_merge(row, rows[j], normalize_address(town)):
                    dsu.union(i, j)
            candidates.append(i)

    groups = {}
    for i in range(len(rows)):
        groups.setdefault(dsu.find(i), []).append(i)
    normalized = []
    for idxs in groups.values():
        group_rows = [rows[i] for i in idxs]
        merged = merge_rows(group_rows, idxs)
        normalized.append(merged)
        if verbose and len(idxs) > 1:
            print(f"merged {len(idxs)} rows -> {merged['canonical_name']}")

    normalized.sort(
        key=lambda r: (r.get("canonical_name", "").lower(), r.get("formatted_address", "").lower())
    )
    return normalized


def main() -> int:
    parser = argparse.ArgumentParser(description="Normalize raw hotel list into one row per hotel.")
    parser.add_argument("--input", required=True, help="Raw hotel CSV")
    parser.add_argument("--output", required=True, help="Normalized hotel CSV")
    parser.add_argument("--town", default="Fiss", help="Town name used as locality guard")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    rows = load_csv_with_fallback(Path(args.input))
    if not rows:
        print("Input CSV is empty.")
        return 1

    normalized = normalize_rows(rows, town=args.town, verbose=args.verbose)
    if any("draft_status" in r or "sent_status" in r for r in rows):
        parser.error("Use a raw discovery list, never an outreach tracker")
    if Path(args.output).exists():
        parser.error("Choose a new output file")
    write_csv(Path(args.output), normalized, OUTPUT_FIELDS)

    print(f"Input rows: {len(rows)}")
    print(f"Normalized rows: {len(normalized)}")
    print(f"Merged away: {len(rows) - len(normalized)}")
    print(f"Wrote: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
