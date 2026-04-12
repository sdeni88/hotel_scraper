#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Set, Tuple
from urllib.parse import urlparse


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
    "email",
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
    parent: List[int]
    rank: List[int]

    @classmethod
    def create(cls, n: int) -> "DSU":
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


def load_csv_with_fallback(path: Path) -> List[Dict[str, str]]:
    encodings = ["utf-8", "utf-8-sig", "cp1252", "latin1"]
    for enc in encodings:
        try:
            with path.open("r", newline="", encoding=enc) as f:
                return list(csv.DictReader(f))
        except UnicodeDecodeError:
            continue
    raise RuntimeError(f"Could not read CSV with supported encodings: {path}")


def save_csv(path: Path, rows: List[Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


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
    if domain.startswith("www."):
        domain = domain[4:]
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


def tokenize_name(name: str) -> List[str]:
    text = strip_accents((name or "").lower())
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    tokens = [t for t in normalize_whitespace(text).split(" ") if t]
    tokens = [t for t in tokens if t not in COMMON_HOTEL_WORDS and t not in TOWN_STOPWORDS]
    return tokens


def normalize_name(name: str) -> str:
    return " ".join(tokenize_name(name))


def jaccard_similarity(a: Set[str], b: Set[str]) -> float:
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


def row_score(row: Dict[str, str]) -> int:
    score = 0
    if row.get("website_uri"):
        score += 30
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


def merge_rows(group_rows: List[Dict[str, str]], row_indices: List[int]) -> Dict[str, str]:
    master = max(group_rows, key=row_score)
    merged = dict(master)

    def best_rating(rows: List[Dict[str, str]]) -> Tuple[str, str]:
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
    merged["types"] = ",".join(sorted({
        t.strip()
        for r in group_rows
        for t in (r.get("types", "") or "").split(",")
        if t.strip()
    }))
    merged["google_maps_uri"] = best_nonempty(
        master.get("google_maps_uri", ""),
        *[r.get("google_maps_uri", "") for r in group_rows],
    )

    merged["source_count"] = str(len(group_rows))
    merged["merged_place_ids"] = ",".join(sorted({
        str(r.get("id", "")).strip()
        for r in group_rows
        if str(r.get("id", "")).strip()
    }))
    merged["merged_names"] = " | ".join(sorted({
        str(r.get("name", "")).strip()
        for r in group_rows
        if str(r.get("name", "")).strip()
    }))
    merged["merged_row_indices"] = ",".join(str(i) for i in sorted(row_indices))

    return {field: merged.get(field, "") for field in OUTPUT_FIELDS}


def should_merge(a: Dict[str, str], b: Dict[str, str], town_norm: str) -> bool:
    a_domain = normalize_domain(a.get("website_uri", ""))
    b_domain = normalize_domain(b.get("website_uri", ""))
    if a_domain and b_domain and a_domain == b_domain:
        return True

    a_phone = normalize_phone(best_nonempty(a.get("international_phone_number", ""), a.get("national_phone_number", "")))
    b_phone = normalize_phone(best_nonempty(b.get("international_phone_number", ""), b.get("national_phone_number", "")))
    if a_phone and b_phone and a_phone == b_phone:
        return True

    a_name_tokens = set(tokenize_name(a.get("name", "")))
    b_name_tokens = set(tokenize_name(b.get("name", "")))
    name_sim = jaccard_similarity(a_name_tokens, b_name_tokens)

    a_addr = normalize_address(a.get("formatted_address", ""))
    b_addr = normalize_address(b.get("formatted_address", ""))
    same_addr = bool(a_addr and b_addr and a_addr == b_addr)

    # Conservative merge rules
    if same_addr and name_sim >= 0.5:
        return True

    if name_sim >= 0.8:
        # Same town guard
        a_full = normalize_address(a.get("formatted_address", ""))
        b_full = normalize_address(b.get("formatted_address", ""))
        if town_norm in a_full and town_norm in b_full:
            return True

    return False


def normalize_rows(rows: List[Dict[str, str]], town: str, verbose: bool = False) -> List[Dict[str, str]]:
    if not rows:
        return []

    town_norm = normalize_address(town)
    dsu = DSU.create(len(rows))

    # Strong-key indexes
    domain_map: Dict[str, List[int]] = defaultdict(list)
    phone_map: Dict[str, List[int]] = defaultdict(list)
    name_map: Dict[str, List[int]] = defaultdict(list)

    for i, row in enumerate(rows):
        domain = normalize_domain(row.get("website_uri", ""))
        phone = normalize_phone(best_nonempty(row.get("international_phone_number", ""), row.get("national_phone_number", "")))
        name_norm = normalize_name(row.get("name", ""))

        if domain:
            domain_map[domain].append(i)
        if phone:
            phone_map[phone].append(i)
        if name_norm:
            name_map[name_norm].append(i)

    # Union by strong keys
    for indices in domain_map.values():
        for j in range(1, len(indices)):
            dsu.union(indices[0], indices[j])

    for indices in phone_map.values():
        for j in range(1, len(indices)):
            dsu.union(indices[0], indices[j])

    # Candidate pairs by normalized name
    for indices in name_map.values():
        if len(indices) < 2:
            continue
        for x in range(len(indices)):
            for y in range(x + 1, len(indices)):
                i, j = indices[x], indices[y]
                if should_merge(rows[i], rows[j], town_norm):
                    dsu.union(i, j)

    # Secondary near-duplicate pass on grouped candidates with same address prefix or similar names
    buckets: Dict[str, List[int]] = defaultdict(list)
    for i, row in enumerate(rows):
        name_tokens = tokenize_name(row.get("name", ""))
        bucket_key = " ".join(name_tokens[:2]) if name_tokens else normalize_address(row.get("formatted_address", ""))[:20]
        if bucket_key:
            buckets[bucket_key].append(i)

    for indices in buckets.values():
        if len(indices) < 2:
            continue
        for x in range(len(indices)):
            for y in range(x + 1, len(indices)):
                i, j = indices[x], indices[y]
                if dsu.find(i) == dsu.find(j):
                    continue
                if should_merge(rows[i], rows[j], town_norm):
                    dsu.union(i, j)

    groups: Dict[int, List[int]] = defaultdict(list)
    for i in range(len(rows)):
        groups[dsu.find(i)].append(i)

    normalized: List[Dict[str, str]] = []
    for root, idxs in groups.items():
        group_rows = [rows[i] for i in idxs]
        merged = merge_rows(group_rows, idxs)
        normalized.append(merged)
        if verbose and len(idxs) > 1:
            print(f"merged {len(idxs)} rows -> {merged['canonical_name']}")

    normalized.sort(key=lambda r: (r.get("canonical_name", "").lower(), r.get("formatted_address", "").lower()))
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
    save_csv(Path(args.output), normalized)

    print(f"Input rows: {len(rows)}")
    print(f"Normalized rows: {len(normalized)}")
    print(f"Merged away: {len(rows) - len(normalized)}")
    print(f"Wrote: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
