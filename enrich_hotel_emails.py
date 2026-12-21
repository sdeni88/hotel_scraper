#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import time
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from hotel_store import read_csv, valid_email, write_csv
from hotel_web import download

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0 Safari/537.36"
)

EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[A-Za-z]{2,}\b")

BAD_EMAIL_PREFIXES = {
    "example",
    "test",
    "sample",
    "demo",
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "webmaster",
}

BAD_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "email.com", "domain.com"}

CONTACT_KEYWORDS = [
    "contact",
    "kontakt",
    "impressum",
    "about",
    "ueber-uns",
    "uber-uns",
    "about-us",
    "contacts",
    "reach-us",
    "team",
    "booking",
    "reservation",
    "reservierung",
    "anfrage",
    "request",
]


def looks_like_real_email(email: str) -> bool:
    email = email.strip().lower()
    if not valid_email(email):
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


def score_email(email: str, site_domain: str) -> tuple[int, int]:
    email = email.lower().strip()
    local, _, domain = email.partition("@")
    score = 0

    normalized_site = site_domain.replace("www.", "")
    normalized_email_domain = domain.replace("www.", "")

    if normalized_email_domain == normalized_site:
        score += 100
    elif normalized_email_domain.endswith("." + normalized_site) or normalized_site.endswith(
        "." + normalized_email_domain
    ):
        score += 60

    if any(
        word in local
        for word in ["info", "reserv", "booking", "book", "kontakt", "contact", "office", "hotel"]
    ):
        score += 20

    if any(word in local for word in ["sales", "marketing", "career", "jobs", "hr", "webmaster"]):
        score -= 10

    return (score, -len(email))


def extract_emails_from_text(text: str) -> set[str]:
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
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)

    return {e for e in EMAIL_RE.findall(text) if looks_like_real_email(e)}


def candidate_contact_links(base_url: str, soup: BeautifulSoup) -> list[str]:
    urls: list[str] = []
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
        "/contact",
        "/kontakt",
        "/impressum",
        "/about",
        "/about-us",
        "/contact.html",
        "/kontakt.html",
        "/impressum.html",
    ]:
        urls.append(urljoin(base_url, path))

    seen = set()
    deduped = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            deduped.append(url)

    return deduped[:8]


def contact_for(row, max_pages=6, pause=0.3):
    website = row.get("website_uri", "").strip()
    if not website:
        return {"email_status": "no_website"}
    domain = (urlparse(website).hostname or "").removeprefix("www.")
    pages, found, visited = [website], {}, set()
    form = ""
    failed = False
    while pages and len(visited) < max_pages:
        url = pages.pop(0)
        if url in visited:
            continue
        visited.add(url)
        if len(visited) > 1:
            time.sleep(pause)
        try:
            html, _, final = download(url)
        except (OSError, ValueError):
            failed = True
            continue
        if (urlparse(final).hostname or "").removeprefix("www.") != domain:
            failed = True
            continue
        soup = BeautifulSoup(html, "lxml")
        if url == website:
            pages.extend(candidate_contact_links(final, soup))
        if soup.select_one("form textarea, form input[type=email]") and not form:
            form = final
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        emails = extract_emails_from_text(soup.get_text(" ", strip=True))
        for anchor in soup.select("a[href]"):
            href = anchor.get("href", "")
            if href.casefold().startswith("mailto:"):
                address = href[7:].split("?", 1)[0].strip()
                if looks_like_real_email(address):
                    emails.add(address)
        for email in sorted(emails):
            found.setdefault(email.lower(), final)
    result = {"contact_form": form, "email_status": "fetch_error" if failed else "not_found"}
    if not found:
        return result
    ranked = sorted(sorted(found), key=lambda e: score_email(e, domain), reverse=True)
    email = ranked[0]
    local, host = email.split("@")
    direct = local in {
        "info",
        "office",
        "reception",
        "rezeption",
        "booking",
        "bookings",
        "contact",
        "kontakt",
        "reservation",
        "reservations",
        "reservierung",
        "reservierungen",
        "hotel",
        "anfrage",
    }
    trusted = row.get("website_source") == "places"
    high = host == domain and direct and trusted
    confidence = "high" if high else "medium" if host == domain or direct else "low"
    reason = "direct hotel mailbox" if high else "check site ownership and mailbox purpose"
    result.update(
        email_confidence=confidence,
        email_source=found[email],
        email_reason=reason,
        email_status="found" if high else "review",
    )
    if confidence == "low":
        result["email_candidate"] = email
    else:
        result["email"] = email
    return result


def find_email_for_website(website_url, max_pages=6, per_page_sleep=0.3):
    result = contact_for({"website_uri": website_url}, max_pages, per_page_sleep)
    return result.get("email", "")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Find and assess published contact details.")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--website-column", default="website_uri")
    parser.add_argument("--email-column", default="email")
    parser.add_argument("--max-pages", type=int, default=6)
    parser.add_argument("--sleep", type=float, default=0.6)
    parser.add_argument("--page-sleep", type=float, default=0.3)
    parser.add_argument("--only-missing", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.max_pages < 1:
        parser.error("Use a positive page limit")
    if args.output.exists() and not args.resume:
        parser.error("Choose a new output file or use --resume")
    rows = read_csv(args.output if args.resume else args.input)
    if (
        not rows
        or args.website_column not in rows[0]
        or {"sent_status", "draft_status"} & rows[0].keys()
    ):
        parser.error("Use a nonempty property list with a website column, never a tracker")
    for i, row in enumerate(rows):
        email = row.setdefault(args.email_column, "").strip()
        if email and (args.only_missing or row.get("email_confidence") == "verified"):
            continue
        if args.resume and row.get("email_status") not in {"", None, "fetch_error"}:
            continue
        if args.verbose:
            print(f"[{i + 1}/{len(rows)}] {row.get('canonical_name') or row.get('name')}")
        result = contact_for(
            dict(row, website_uri=row[args.website_column]), args.max_pages, args.page_sleep
        )
        row[args.email_column] = result.pop("email", email)
        for field in (
            "email_candidate",
            "email_source",
            "email_confidence",
            "email_reason",
            "contact_form",
        ):
            row[field] = result.get(field, "")
        row.update(result)
        write_csv(args.output, rows)
        time.sleep(args.sleep)
    write_csv(args.output, rows)
    print(
        f"Wrote {len(rows)} rows, {sum(r.get('email_confidence') == 'high' for r in rows)} high-confidence"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
