"""Discover and import a trip locally. This command never opens Gmail."""

import argparse
import json
import re
from contextlib import closing
from pathlib import Path

from filelock import FileLock

import enrich_hotel_emails
import scrape_hotels_google_places
from hotel_store import (
    atomic_file,
    connect,
    load_settings,
    read_csv,
    register,
    reuse_contact,
    settings,
    write_csv,
)
from normalize_hotels import normalize_rows


def prepare(args):
    config = json.loads(args.config.read_text(encoding="utf-8"))
    trip = settings(config)
    towns = config.get("destinations", [trip["town"]])
    if (
        not isinstance(towns, list)
        or not towns
        or not all(isinstance(t, str) and t.strip() for t in towns)
    ):
        raise ValueError("destinations must list town names")
    if args.db.exists():
        with closing(connect(args.db)) as db:
            if db.execute("SELECT 1 FROM trips WHERE trip=?", (args.trip,)).fetchone():
                if load_settings(db, args.trip) != trip:
                    raise ValueError("Use a new trip ID for a different trip")
    folder = args.work_dir / args.trip
    manifest = folder / "plan.json"
    if args.resume:
        if json.loads(manifest.read_text(encoding="utf-8")) != config:
            raise ValueError("Use the original search configuration to resume")
    else:
        if manifest.exists():
            raise ValueError("Use --resume or choose a new trip")
        with atomic_file(manifest) as f:
            json.dump(config, f)
    sources = []
    for i, town in enumerate(towns):
        raw = folder / f"{i + 1}-raw.csv"
        normalized = folder / f"{i + 1}-normalized.csv"
        enriched = folder / f"{i + 1}-contacts.csv"
        if not normalized.exists():
            cmd = [
                "--town",
                town,
                "--csv",
                str(raw),
                "--max-calls",
                str(args.max_calls),
                "--max-searches",
                str(args.max_searches),
                "--language",
                trip["language"],
            ]
            for url in config.get("directories", {}).get(town, []):
                cmd.extend(["--directory", url])
            for seed in config.get("seeds", {}).get(town, []):
                cmd.extend(["--seed-csv", seed])
            if args.no_places:
                cmd.append("--no-places")
            if args.resume and raw.with_suffix(".csv.checkpoint.json").exists():
                cmd.append("--resume")
            scrape_hotels_google_places.main(cmd)
            rows = normalize_rows(read_csv(raw), town.split(",")[0])
            if not rows:
                raise ValueError(
                    f"No properties in {town}. Check address formatting and directory sources."
                )
            if args.db.exists():
                with closing(connect(args.db)) as db:
                    for row in rows:
                        reuse_contact(db, row)
            write_csv(normalized, rows)
        cmd = ["--input", str(normalized), "--output", str(enriched), "--only-missing"]
        if args.resume and enriched.exists():
            cmd.append("--resume")
        if enrich_hotel_emails.main(cmd):
            raise ValueError(f"Enrichment failed for {town}")
        sources.extend(read_csv(enriched))
    register(args.db, args.trip, trip, sources)
    print(f"Imported {len(sources)} property records. Review contacts in {folder} before drafting.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--trip", required=True)
    parser.add_argument("--work-dir", type=Path, default=Path("data"))
    parser.add_argument("--db", type=Path, default=Path("data/hotels.sqlite"))
    parser.add_argument(
        "--max-calls", type=int, default=400, help="Google requests per town per invocation"
    )
    parser.add_argument("--max-searches", type=int, default=50, help="Website lookups per town")
    parser.add_argument("--no-places", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", args.trip):
        parser.error("Use a simple trip ID")
    args.work_dir.mkdir(exist_ok=True, parents=True)
    try:
        with FileLock(str(args.work_dir / (args.trip + ".lock")), timeout=0):
            prepare(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
