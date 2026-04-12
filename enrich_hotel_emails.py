#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import re
import time
from html import unescape
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0 Safari/537.36"
)

EMAIL_RE = re.compile(
    r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[A-Za-z]{2,}\b"
)

BAD_EMAIL_PREFIXES = {
    "example", "test", "sample", "demo", "noreply", "no-reply",
    "donotreply", "do-not-reply", "webmaster"
}

BAD_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net",
    "email.com", "domain.com"
}

CONTACT_KEYWORDS = [
    "contact", "kontakt", "impressum", "about", "ueber-uns", "uber-uns",
    "about-us", "contacts", "reach-us", "team", "booking", "reservation",
    "reservierung", "anfrage", "request"
]


def looks_like_real_email(email: str) -> bool:
    email = email.strip().lower()
    if not email or "@" not in email:
        return False

    local, _, domain = email.partition("@")
    if not local or not domain:
        return False

    if local in BAD_EMAIL_PREFIXES:
        return False

    if domain in BAD_EMAIL_DOMAINS:
        return False

    if domain.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".css", ".js")):
        return False

    return True


def score_email(email: str, site_domain: str) -> Tuple[int, int]:
    email = email.lower().strip()
    local, _, domain = email.partition("@")
    score = 0

    normalized_site = site_domain.replace("www.", "")
    normalized_email_domain = domain.replace("www.", "")

    if normalized_email_domain == normalized_site:
        score += 100
    elif normalized_email_domain.endswith("." + normalized_site) or normalized_site.endswith("." + normalized_email_domain):
        score += 60

    if any(word in local for word in ["info", "reserv", "booking", "book", "kontakt", "contact", "office", "hotel"]):
        score += 20

    if any(word in local for word in ["sales", "marketing", "career", "jobs", "hr", "webmaster"]):
        score -= 10

    return (score, -len(email))


def extract_emails_from_text(text: str) -> Set[str]:
    if not text:
        return set()

    text = unescape(text)

    replacements = [
        (r"\s*\(at\)\s*", "@"),
        (r"\s*\[at\]\s*", "@"),
        (r"\s+at\s+", "@"),
        (r"\s*\(dot\)\s*", "."),
        (r"\s*\[dot\]\s*", "."),
        (r"\s+dot\s+", "."),
    ]
    for pattern, repl in replacements:
        text = re.sub(pattern, repl, text, flags=re.I)

    return {e for e in EMAIL_RE.findall(text) if looks_like_real_email(e)}


def fetch_html(session: requests.Session, url: str, timeout: int = 15) -> Optional[str]:
    try:
        resp = session.get(url, timeout=timeout, allow_redirects=True)
        if resp.status_code >= 400:
            return None

        content_type = resp.headers.get("Content-Type", "").lower()
        if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
            return None

        return resp.text
    except requests.RequestException:
        return None


def candidate_contact_links(base_url: str, soup: BeautifulSoup) -> List[str]:
    urls: List[str] = []
    base_host = urlparse(base_url).netloc.replace("www.", "")

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        text = " ".join(a.stripped_strings).lower()
        href_lower = href.lower()

        if href_lower.startswith("mailto:"):
            continue

        absolute = urljoin(base_url, href)
        parsed = urlparse(absolute)

        if parsed.scheme not in {"http", "https"}:
            continue

        host = parsed.netloc.replace("www.", "")
        if host != base_host:
            continue

        page_hint = (parsed.path + " " + text).lower()
        if any(k in page_hint for k in CONTACT_KEYWORDS):
            urls.append(absolute)

    for path in [
        "/contact", "/kontakt", "/impressum", "/about", "/about-us",
        "/contact.html", "/kontakt.html", "/impressum.html"
    ]:
        urls.append(urljoin(base_url, path))

    seen = set()
    deduped = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            deduped.append(url)

    return deduped[:8]


def find_email_for_website(
    website_url: str,
    max_pages: int = 6,
    per_page_sleep: float = 0.3,
) -> str:
    if not website_url:
        return ""

    parsed = urlparse(website_url)
    if parsed.scheme not in {"http", "https"}:
        return ""

    site_domain = parsed.netloc.replace("www.", "").lower()
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    visited: Set[str] = set()
    emails: Set[str] = set()

    def scan_url(url: str) -> Optional[BeautifulSoup]:
        if url in visited or len(visited) >= max_pages:
            return None

        visited.add(url)
        html = fetch_html(session, url)
        if not html:
            return None

        emails.update(extract_emails_from_text(html))
        
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            soup = BeautifulSoup(html, "html.parser")

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().startswith("mailto:"):
                email = href.split(":", 1)[1].split("?", 1)[0].strip()
                if looks_like_real_email(email):
                    emails.add(email)

        time.sleep(per_page_sleep)
        return soup

    soup = scan_url(website_url)
    if soup:
        for link in candidate_contact_links(website_url, soup):
            if len(visited) >= max_pages:
                break
            scan_url(link)

    valid = [e for e in emails if looks_like_real_email(e)]
    if not valid:
        return ""

    valid.sort(key=lambda e: score_email(e, site_domain), reverse=True)
    return valid[0]


def read_csv(path: Path) -> Tuple[List[Dict[str, str]], List[str]]:
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fieldnames = reader.fieldnames or []
    return rows, fieldnames


def write_csv(path: Path, rows: List[Dict[str, str]], fieldnames: List[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Enrich hotel CSV with email addresses scraped from each website.")
    parser.add_argument("--input", required=True, help="Input CSV path")
    parser.add_argument("--output", required=True, help="Output CSV path")
    parser.add_argument("--website-column", default="website_uri", help="Column containing the website URL")
    parser.add_argument("--email-column", default="email", help="Column to write the discovered email into")
    parser.add_argument("--max-pages", type=int, default=6, help="Max pages to scan per site")
    parser.add_argument("--sleep", type=float, default=0.6, help="Sleep between websites")
    parser.add_argument("--page-sleep", type=float, default=0.3, help="Sleep between pages on the same site")
    parser.add_argument("--only-missing", action="store_true", help="Only scrape rows where the email column is blank")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    input_path = Path(args.input)
    output_path = Path(args.output)

    rows, fieldnames = read_csv(input_path)
    if not rows:
        print("Input CSV is empty.")
        return 1

    if args.website_column not in fieldnames:
        print(f"Column '{args.website_column}' not found in input CSV.")
        return 1

    extra_columns = [args.email_column, "email_status"]
    for col in extra_columns:
        if col not in fieldnames:
            fieldnames.append(col)

    total = len(rows)
    found = 0

    for i, row in enumerate(rows, start=1):
        existing_email = (row.get(args.email_column) or "").strip()
        website = (row.get(args.website_column) or "").strip()

        if args.only_missing and existing_email:
            row["email_status"] = "skipped_existing"
            continue

        if args.verbose:
            name = row.get("name") or row.get("displayName") or f"row {i}"
            print(f"[{i}/{total}] {name} -> {website or 'no website'}")

        if not website:
            row[args.email_column] = existing_email
            row["email_status"] = "no_website"
            continue

        email = find_email_for_website(
            website_url=website,
            max_pages=args.max_pages,
            per_page_sleep=args.page_sleep,
        )

        if email:
            row[args.email_column] = email
            row["email_status"] = "found"
            found += 1
        else:
            row[args.email_column] = existing_email
            row["email_status"] = "not_found"

        time.sleep(args.sleep)

    write_csv(output_path, rows, fieldnames)
    print(f"Wrote {len(rows)} rows to {output_path}")
    print(f"Found emails for {found} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
