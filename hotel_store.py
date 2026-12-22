"""Atomic CSV compatibility and durable local trip storage."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

from filelock import FileLock

SETTINGS = (
    "town",
    "checkin",
    "checkout",
    "guests",
    "children",
    "sender_name",
    "from_email",
    "language",
    "preferences",
)
PROPERTY_FIELDS = {
    "canonical_name",
    "name",
    "formatted_address",
    "website_uri",
    "website_source",
    "latitude",
    "longitude",
    "rating",
    "user_rating_count",
    "google_maps_uri",
    "national_phone_number",
    "international_phone_number",
    "merged_place_ids",
    "contact_form",
    "source_url",
    "price_level",
    "types",
    "id",
    "property_id",
    "email",
    "email_source",
    "email_reason",
    "email_confidence",
    "email_status",
    "excluded",
    "notes",
    "email_candidate",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    trip TEXT PRIMARY KEY, settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hotels (
    hotel TEXT PRIMARY KEY, details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
    hotel TEXT PRIMARY KEY REFERENCES hotels, email TEXT NOT NULL, domain TEXT NOT NULL,
    source TEXT NOT NULL, verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS enquiries (
    trip TEXT REFERENCES trips, hotel TEXT REFERENCES hotels,
    snapshot TEXT NOT NULL, PRIMARY KEY (trip, hotel)
);
CREATE TABLE IF NOT EXISTS messages (
    trip TEXT, hotel TEXT, message_id TEXT, received TEXT, details TEXT NOT NULL,
    PRIMARY KEY (trip, hotel, message_id),
    FOREIGN KEY (trip, hotel) REFERENCES enquiries
);
CREATE TABLE IF NOT EXISTS offers (
    trip TEXT, hotel TEXT, message_id TEXT, option_number INTEGER, details TEXT NOT NULL,
    PRIMARY KEY (trip, hotel, message_id, option_number),
    FOREIGN KEY (trip, hotel, message_id) REFERENCES messages ON DELETE CASCADE
);
"""


@contextmanager
def atomic_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", newline="", encoding="utf-8"
    ) as f:
        tmp = Path(f.name)
    try:
        with tmp.open("w", newline="", encoding="utf-8") as out:
            yield out
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        if any(None in r or None in r.values() for r in rows):
            raise ValueError(f"Malformed CSV rows in {path}")
        return rows


def write_csv(path, rows, fields=()):
    columns = dict.fromkeys(fields)
    for row in rows:
        columns.update(dict.fromkeys(row))
    if not columns:
        return
    with atomic_file(Path(path)) as f:
        writer = csv.DictWriter(f, fieldnames=list(columns))
        writer.writeheader()
        writer.writerows(rows)


def settings(values):
    result = {k: str(values[k]).strip() if values.get(k) is not None else "" for k in SETTINGS}
    result["language"] = result["language"] or "de"
    missing = [k for k in SETTINGS[:6] if not result[k]]
    if missing:
        raise ValueError(f"Missing trip settings: {', '.join(missing)}")
    if result["language"] not in ("de", "en") or int(result["guests"]) <= 0:
        raise ValueError("Use en/de and a positive adult count")
    if date.fromisoformat(result["checkout"]) <= date.fromisoformat(result["checkin"]):
        raise ValueError("Check-out must follow check-in")
    if result["from_email"] and not valid_email(result["from_email"]):
        raise ValueError("Invalid sender address")
    return result


def valid_email(value):
    return bool(re.fullmatch(r"[a-zA-Z0-9._%+'-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", value))


def eligible(row):
    if row.get("excluded", "").strip().lower() in {"yes", "true", "1"}:
        return False
    if not valid_email(row.get("email", "").strip()):
        return False
    confidence = row.get("email_confidence", "").lower()
    # Legacy, hand-maintained lists without crawler metadata remain usable.
    return confidence in {"high", "verified"} or (
        not confidence and not row.get("email_status") and not row.get("website_source")
    )


def property_key(row):
    if row.get("property_id"):
        return row["property_id"]
    ids = row.get("merged_place_ids") or row.get("id")
    if ids:
        return ids.split(",")[0].strip()
    name = row.get("canonical_name") or row.get("name")
    if not name or not row.get("formatted_address"):
        raise ValueError("Need a property ID or both name and address")
    raw = f"{name}|{row['formatted_address']}".casefold().encode()
    return "local-" + hashlib.sha256(raw).hexdigest()[:24]


def connect(path, writable=False):
    uri = Path(path).resolve().as_uri() + ("?mode=rwc" if writable else "?mode=ro")
    db = sqlite3.connect(uri, uri=True, timeout=10)
    db.execute("PRAGMA foreign_keys = ON")
    return db


def domain(row):
    return (urlparse(row.get("website_uri", "")).hostname or "").removeprefix("www.")


def reuse_contact(db, row):
    if row.get("email") or not domain(row) or row.get("website_source") == "search_fallback":
        return
    verified = db.execute(
        "SELECT email,source FROM contacts WHERE hotel=? AND domain=?",
        (property_key(row), domain(row)),
    ).fetchone()
    if verified:
        row.update(
            email=verified[0],
            email_source=verified[1],
            email_confidence="verified",
            email_status="reused",
        )


def register(path, trip, config, rows):
    """Import new properties without replacing any live correspondence."""
    config = settings(config)
    if not rows or not trip.strip():
        raise ValueError("Provide a trip ID and a non-empty property list")
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path.resolve()) + ".lock", timeout=0), closing(connect(path, True)) as db, db:
        db.executescript(SCHEMA)
        db.execute("INSERT OR IGNORE INTO trips VALUES (?,?)", (trip, json.dumps(config)))
        if load_settings(db, trip) != config:
            raise ValueError("Trip already has different settings. Use a new trip ID.")
        for raw in rows:
            key = property_key(raw)
            row = {k: v for k, v in raw.items() if k in PROPERTY_FIELDS}
            row["property_id"] = key
            existing = db.execute(
                "SELECT snapshot FROM enquiries WHERE trip=? AND hotel=?", (trip, key)
            ).fetchone()
            if existing:
                old = json.loads(existing[0])
                if old.get("draft_id") or old.get("sent_status") or old.get("draft_status"):
                    continue
            reuse_contact(db, row)
            payload = json.dumps(row)
            db.execute(
                "INSERT INTO hotels VALUES (?,?) ON CONFLICT(hotel) DO UPDATE SET details=excluded.details",
                (key, payload),
            )
            if (
                eligible(row)
                and row.get("email_confidence") == "verified"
                and row.get("email_status") != "reused"
            ):
                db.execute(
                    "INSERT OR REPLACE INTO contacts(hotel,email,domain,source) VALUES (?,?,?,?)",
                    (key, row["email"], domain(row), row.get("email_source", "")),
                )
            db.execute(
                """INSERT INTO enquiries VALUES (?,?,?) ON CONFLICT(trip,hotel)
                          DO UPDATE SET snapshot=excluded.snapshot""",
                (trip, key, payload),
            )


def load_settings(db, trip):
    row = db.execute("SELECT settings FROM trips WHERE trip=?", (trip,)).fetchone()
    if not row:
        raise ValueError(f"Unknown trip: {trip}")
    return json.loads(row[0])


def load_rows(db, trip):
    return [
        json.loads(r[0])
        for r in db.execute("SELECT snapshot FROM enquiries WHERE trip=? ORDER BY rowid", (trip,))
    ]


class Tracker:
    def __init__(self, path, trip, db, rows, config, readonly, email_column):
        self.path, self.trip, self.db = path, trip, db
        self.rows, self.config, self.readonly = rows, config, readonly
        self.email_column = email_column
        self.working = [dict(row, email=row.get(email_column, "").strip().lower()) for row in rows]

    def save(self, row, message=None):
        if self.readonly:
            raise RuntimeError("Read-only tracker")
        if self.db is None:
            output = []
            for old, current in zip(self.rows, self.working):
                record = dict(current)
                if self.email_column != "email":
                    record.pop("email")
                    if "email" in old:
                        record["email"] = old["email"]
                if self.config:
                    record["trip_settings"] = json.dumps(self.config)
                output.append(record)
            write_csv(self.path, output)
            return
        key = self.trip, row["property_id"]
        with self.db:
            self.db.execute(
                "UPDATE enquiries SET snapshot=? WHERE trip=? AND hotel=?", (json.dumps(row), *key)
            )
            if message:
                message_key = (*key, message["id"])
                self.db.execute(
                    "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?)",
                    (*message_key, message["received"], json.dumps(message)),
                )
                for i, offer in enumerate(message.get("offers", [])):
                    self.db.execute(
                        "INSERT INTO offers VALUES (?,?,?,?,?)",
                        (*message_key, i, json.dumps(offer)),
                    )


@contextmanager
def open_tracker(args, readonly):
    from contextlib import nullcontext

    path = Path(args.db or args.tracker).resolve()
    with nullcontext() if readonly else FileLock(str(path) + ".lock", timeout=0):
        if args.db:
            if not args.trip or args.email_column != "email" or not path.is_file():
                raise ValueError("Use an existing --db with --trip and its standard email column")
            with closing(connect(path, not readonly)) as db:
                yield Tracker(
                    path,
                    args.trip,
                    db,
                    load_rows(db, args.trip),
                    load_settings(db, args.trip),
                    readonly,
                    "email",
                )
        else:
            rows = read_csv(path)
            if not rows or args.email_column not in rows[0]:
                raise ValueError("Use an enriched tracker containing the email column")
            configs = {row["trip_settings"] for row in rows if row.get("trip_settings")}
            if len(configs) > 1:
                raise ValueError("Tracker contains multiple trips")
            config = json.loads(configs.pop()) if configs else {}
            yield Tracker(path, None, None, rows, config, readonly, args.email_column)
