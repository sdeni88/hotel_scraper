#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import random
import re
import email.utils
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from google_auth_oauthlib.flow import InstalledAppFlow
from google import genai


SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
]

GERMAN_MONTHS = {
    1: "Januar",
    2: "Februar",
    3: "März",
    4: "April",
    5: "Mai",
    6: "Juni",
    7: "Juli",
    8: "August",
    9: "September",
    10: "Oktober",
    11: "November",
    12: "Dezember",
}

DEFAULT_SUBJECT = "Anfrage zur Verfügbarkeit – {checkin_short}–{checkout_full}"

DEFAULT_INITIAL_TEMPLATE = """Sehr geehrte Damen und Herren,

ich plane einen Aufenthalt in {town} und möchte gerne anfragen, ob Sie für den folgenden Zeitraum noch Verfügbarkeiten haben:

- Anreise: {checkin_de}
- Abreise: {checkout_de}
- Erwachsene: {guests}
- Kinder: {children}

Falls verfügbar, würden wir ein familienfreundliches Zimmer oder Apartment mit Küchenzeile und einem separaten Schlafzimmer bevorzugen.

Könnten Sie mir bitte mitteilen:
- ob für diesen Zeitraum noch Verfügbarkeit besteht
- welche Zimmer- oder Apartmentoptionen Sie empfehlen würden
- den Gesamtpreis für den Aufenthalt
- ob Frühstück inkludiert ist
- Ihre Stornierungsbedingungen

Vielen Dank im Voraus. Ich freue mich auf Ihre Rückmeldung.

Mit freundlichen Grüßen
{sender_name}
"""

DEFAULT_FOLLOWUP_TEMPLATE = """Sehr geehrte Damen und Herren,

ich wollte mich kurz nach meiner vorherigen Anfrage erkundigen, ob für den Zeitraum vom {checkin_de} bis {checkout_de} noch eine Verfügbarkeit besteht.

Wir suchen für 2 Erwachsene und 1 Kind ({child_age}) nach Möglichkeit ein familienfreundliches Zimmer oder Apartment mit Küchenzeile und separatem Schlafzimmer.

Falls Sie in diesem Zeitraum noch etwas Passendes frei haben, würde ich mich über eine kurze Rückmeldung mit Preis und verfügbaren Optionen sehr freuen.

Vielen Dank im Voraus.

Mit freundlichen Grüßen
{sender_name}
"""

TRACKING_COLUMNS = [
    "draft_status",
    "draft_id",
    "gmail_thread_id",
    "gmail_message_id",
    "outreach_status",
    "sent_status",
    "sent_at",
    "response_status",
    "response_received_at",
    "response_summary",
    "reply_count",
    "last_reply_from",
    "last_reply_subject",
    "last_reply_snippet",
    "reply_positive_signal",
    "quote_status",
    "quote_amount",
    "quote_currency",
    "quote_notes",
    "breakfast_included",
    "cancellation_policy",
    "room_type",
    "kitchenette",
    "separate_bedroom",
    "follow_up_status",
    "follow_up_due_date",
    "follow_up_draft_id",
    "follow_up_draft_created_at",
    "follow_up_sent_at",
    "dedupe_status",
    "dedupe_master_email",
    "subject_line",
    "last_reply_from_email",
    "matched_via",
]

GEMINI_REPLY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "response_status": {
            "type": "string",
            "enum": ["reply_received"],
        },
        "quote_status": {
            "type": "string",
            "enum": [
                "quote_received",
                "offer_received",
                "declined",
                "waitlist",
                "needs_clarification",
                "reply_received",
            ],
        },
        "price_amount": {"type": "string"},
        "currency": {"type": "string"},
        "breakfast_included": {
            "type": "string",
            "enum": ["yes", "no", "unknown"],
        },
        "cancellation_policy": {"type": "string"},
        "room_type": {"type": "string"},
        "kitchenette": {
            "type": "string",
            "enum": ["yes", "no", "unknown"],
        },
        "separate_bedroom": {
            "type": "string",
            "enum": ["yes", "no", "unknown"],
        },
        "needs_follow_up": {"type": "boolean"},
        "summary": {"type": "string"},
    },
    "required": [
        "response_status",
        "quote_status",
        "price_amount",
        "currency",
        "breakfast_included",
        "cancellation_policy",
        "room_type",
        "kitchenette",
        "separate_bedroom",
        "needs_follow_up",
        "summary",
    ],
}


@dataclass
class CommonArgs:
    tracker: Path
    credentials: Path
    token: Path
    email_column: str
    town: str
    checkin: str
    checkout: str
    guests: str
    children: str
    sender_name: str
    from_email: Optional[str]


class RateLimiter:
    def __init__(self, rpm: int):
        self.rpm = rpm
        self.calls = deque()

    def wait(self) -> None:
        if self.rpm <= 0:
            return

        while True:
            now = time.time()

            while self.calls and now - self.calls[0] >= 60:
                self.calls.popleft()

            if len(self.calls) < self.rpm:
                self.calls.append(now)
                return

            sleep_for = 60 - (now - self.calls[0]) + 0.25
            time.sleep(max(sleep_for, 0.25))

def normalize_email_address(value: str) -> str:
    if not value:
        return ""
    _name, addr = email.utils.parseaddr(value)
    return (addr or value).strip().lower()

def build_sender_fallback_query(row: dict) -> str:
    contact_email = normalize_email_address(row.get("email", ""))
    sent_at = (row.get("sent_at") or "").strip()

    parts = []
    if contact_email:
        parts.append(f"from:{contact_email}")

    if sent_at:
        # Gmail query expects YYYY/MM/DD
        date_part = sent_at[:10].replace("-", "/")
        parts.append(f"after:{date_part}")

    return " ".join(parts).strip()


def extract_message_metadata(message: dict) -> tuple[str, str, str, str]:
    payload = message.get("payload", {}) or {}
    headers = payload.get("headers", []) or []

    from_value = get_message_header(headers, "From")
    subject_value = get_message_header(headers, "Subject")
    snippet = message.get("snippet", "")

    internal_date_ms = message.get("internalDate")
    received_at = ""
    if internal_date_ms:
        received_at = datetime.fromtimestamp(
            int(internal_date_ms) / 1000,
            tz=timezone.utc
        ).replace(microsecond=0).isoformat()

    return from_value, subject_value, snippet, received_at


def get_inbound_messages_from_thread(thread: dict) -> list[dict]:
    messages = thread.get("messages", [])
    return [m for m in messages if "SENT" not in set(m.get("labelIds", []))]


def find_reply_by_sender_fallback(service, row: dict, verbose: bool = False) -> tuple[dict, str]:
    """
    Returns:
      (message_dict, matched_via)
    or
      ({}, "")
    """
    query = build_sender_fallback_query(row)
    if not query:
        return {}, ""

    if verbose:
        print(f"sender fallback query: {query}")

    result = service.users().messages().list(
        userId="me",
        q=query,
        maxResults=10,
    ).execute()

    messages = result.get("messages", [])
    if not messages:
        return {}, ""

    contact_email = normalize_email_address(row.get("email", ""))
    candidates = []

    for m in messages:
        try:
            full = service.users().messages().get(
                userId="me",
                id=m["id"],
                format="full",
            ).execute()
        except Exception:
            continue

        label_ids = set(full.get("labelIds", []))
        if "SENT" in label_ids:
            continue

        payload = full.get("payload", {}) or {}
        headers = payload.get("headers", []) or []
        from_header = get_message_header(headers, "From")
        from_email = normalize_email_address(from_header)

        # strict sender match first
        if from_email and from_email == contact_email:
            candidates.append(full)

    if not candidates:
        return {}, ""

    candidates.sort(key=lambda m: int(m.get("internalDate", "0")))
    return candidates[-1], "sender_fallback"

def call_with_backoff(fn, limiter: RateLimiter, max_retries: int = 5, verbose: bool = False):
    for attempt in range(max_retries):
        limiter.wait()
        if verbose:
            print(f"LLM call at {time.strftime('%H:%M:%S')} (attempt {attempt + 1}/{max_retries})")
        try:
            return fn()
        except Exception as e:
            msg = str(e).lower()
            retryable = any(
                token in msg
                for token in [
                    "429",
                    "resource_exhausted",
                    "rate limit",
                    "quota",
                    "too many requests",
                ]
            )
            if not retryable or attempt == max_retries - 1:
                raise

            delay = min(90, (2 ** attempt) + random.uniform(0.5, 1.5))
            if verbose:
                print(f"Retryable error, sleeping {delay:.1f}s: {e}")
            time.sleep(delay)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now_utc().replace(microsecond=0).isoformat()


def format_german_date(value: str) -> str:
    dt = datetime.strptime(value, "%Y-%m-%d")
    return f"{dt.day}. {GERMAN_MONTHS[dt.month]} {dt.year}"


def format_short_german_date(value: str) -> str:
    dt = datetime.strptime(value, "%Y-%m-%d")
    return f"{dt.day}. {GERMAN_MONTHS[dt.month]}"


def parse_isoish_datetime(value: str) -> Optional[datetime]:
    value = (value or "").strip()
    if not value:
        return None

    candidates = [
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%d",
    ]
    for fmt in candidates:
        try:
            dt = datetime.strptime(value, fmt)
            if fmt == "%Y-%m-%d":
                return dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            pass
    return None


def get_gmail_service(credentials_path: Path, token_path: Path):
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=creds)


def load_csv(path: Path) -> List[Dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_csv(path: Path, rows: List[Dict[str, str]]) -> None:
    if not rows:
        return

    fieldnames = list(rows[0].keys())
    for col in TRACKING_COLUMNS:
        if col not in fieldnames:
            fieldnames.append(col)

    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def ensure_defaults(row: Dict[str, str]) -> None:
    defaults = {col: "" for col in TRACKING_COLUMNS}
    defaults.update({"reply_count": "0"})
    for k, v in defaults.items():
        row.setdefault(k, v)


def render_initial_subject(args: CommonArgs) -> str:
    return DEFAULT_SUBJECT.format(
        checkin_short=format_short_german_date(args.checkin),
        checkout_full=format_german_date(args.checkout),
    )


def render_initial_body(args: CommonArgs, template: str) -> str:
    return template.format(
        town=args.town,
        checkin=args.checkin,
        checkout=args.checkout,
        checkin_de=format_german_date(args.checkin),
        checkout_de=format_german_date(args.checkout),
        guests=args.guests,
        children=args.children,
        sender_name=args.sender_name,
    )


def render_followup_body(args: CommonArgs, template: str) -> str:
    return template.format(
        checkin_de=format_german_date(args.checkin),
        checkout_de=format_german_date(args.checkout),
        child_age=args.children,
        sender_name=args.sender_name,
    )


def build_email_message(
    to_email: str,
    subject: str,
    body: str,
    from_email: Optional[str] = None,
    thread_id: Optional[str] = None,
    in_reply_to: Optional[str] = None,
    references: Optional[str] = None,
) -> Dict:
    msg = EmailMessage()
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Date"] = format_datetime(now_utc())
    if from_email:
        msg["From"] = from_email
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
    payload = {"raw": raw}
    if thread_id:
        payload["threadId"] = thread_id
    return payload


def create_draft(
    service,
    to_email: str,
    subject: str,
    body: str,
    from_email: Optional[str] = None,
    thread_id: Optional[str] = None,
    in_reply_to: Optional[str] = None,
    references: Optional[str] = None,
) -> Dict:
    payload = build_email_message(
        to_email=to_email,
        subject=subject,
        body=body,
        from_email=from_email,
        thread_id=thread_id,
        in_reply_to=in_reply_to,
        references=references,
    )
    return service.users().drafts().create(userId="me", body={"message": payload}).execute()


def send_draft(service, draft_id: str) -> Dict:
    return service.users().drafts().send(userId="me", body={"id": draft_id}).execute()


def get_message_header(headers: List[Dict[str, str]], name: str) -> str:
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def get_thread_reply_metadata(service, thread_id: str) -> Tuple[str, str, str]:
    thread = service.users().threads().get(
        userId="me",
        id=thread_id,
        format="metadata",
        metadataHeaders=["Subject", "Message-ID", "References"],
    ).execute()

    messages = thread.get("messages", [])
    if not messages:
        raise RuntimeError(f"No messages in thread {thread_id}")

    last = messages[-1]
    headers = last.get("payload", {}).get("headers", [])
    subject = get_message_header(headers, "Subject")
    message_id_header = get_message_header(headers, "Message-ID")
    references = get_message_header(headers, "References")

    if not subject or not message_id_header:
        raise RuntimeError(f"Missing subject or message-id in thread {thread_id}")

    if references:
        references = f"{references} {message_id_header}".strip()
    else:
        references = message_id_header

    return subject, message_id_header, references


def decode_gmail_body_data(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8", errors="replace")
    except Exception:
        return ""


def html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<script.*?>.*?</script>", " ", html)
    text = re.sub(r"(?is)<style.*?>.*?</style>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def extract_text_from_payload(payload: dict) -> str:
    mime_type = payload.get("mimeType", "")
    body = payload.get("body", {}) or {}

    if mime_type == "text/plain":
        return decode_gmail_body_data(body.get("data", ""))

    if mime_type == "text/html":
        html = decode_gmail_body_data(body.get("data", ""))
        return html_to_text(html)

    parts = payload.get("parts", []) or []
    texts = []
    for part in parts:
        part_text = extract_text_from_payload(part)
        if part_text:
            texts.append(part_text)

    return "\n".join(t for t in texts if t).strip()


def strip_quoted_text(text: str) -> str:
    lines = text.splitlines()
    cleaned = []

    stop_patterns = [
        r"^>+",
        r"^am .* schrieb",
        r"^on .* wrote:",
        r"^from:",
        r"^gesendet:",
        r"^von:",
        r"^subject:",
        r"^betreff:",
        r"^to:",
        r"^an:",
    ]

    for line in lines:
        line_stripped = line.strip()
        if any(re.search(p, line_stripped.lower()) for p in stop_patterns):
            break
        cleaned.append(line)

    text = "\n".join(cleaned).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def get_latest_inbound_full_message(service, thread_id: str) -> Tuple[dict, str]:
    thread = service.users().threads().get(
        userId="me",
        id=thread_id,
        format="full",
    ).execute()

    messages = thread.get("messages", [])
    inbound = [m for m in messages if "SENT" not in set(m.get("labelIds", []))]
    if not inbound:
        return {}, ""

    latest = inbound[-1]
    payload = latest.get("payload", {}) or {}
    text = extract_text_from_payload(payload)
    return latest, text


POSITIVE_PATTERNS = [
    r"\bverfügbar\b",
    r"\bfrei\b",
    r"\bangebot\b",
    r"\bpreis\b",
    r"\bkosten\b",
    r"\bgesamtpreis\b",
    r"\bapartment\b",
    r"\bzimmer\b",
    r"\bwir können\b",
    r"\bwir haben\b",
]

NEGATIVE_PATTERNS = [
    r"\bleider nicht\b",
    r"\bkeine verfügbarkeit\b",
    r"\bausgebucht\b",
    r"\bnicht verfügbar\b",
    r"\bfully booked\b",
]


def classify_reply(snippet: str) -> Tuple[str, str]:
    text = (snippet or "").lower()

    if any(re.search(p, text) for p in NEGATIVE_PATTERNS):
        return "declined", "negative"
    if any(re.search(p, text) for p in POSITIVE_PATTERNS):
        return "quote_received", "positive"
    return "reply_received", "neutral"


def interpret_reply_with_gemini(
    client: genai.Client,
    reply_text: str,
    *,
    town: str,
    checkin: str,
    checkout: str,
    guests: str,
    children: str,
    model: str,
) -> dict:
    prompt = f"""
You extract structured booking information from hotel email replies.

Return JSON only.

Inquiry context:
- Destination: {town}
- Check-in: {checkin}
- Check-out: {checkout}
- Guests: {guests}
- Children: {children}
- Preferences: family-friendly room or apartment, kitchenette, separate bedroom

Classification rules:
- quote_received = clear availability plus a price or clearly bookable priced offer
- offer_received = clear availability but no clear full price
- declined = unavailable / sold out / no availability
- waitlist = waitlist or on-request style response
- needs_clarification = hotel asks for more information before making an offer
- reply_received = replied but none of the above fits clearly

For breakfast_included, kitchenette, separate_bedroom use only:
yes / no / unknown

If information is missing, return empty string, false, or unknown as appropriate.

Hotel reply:
\"\"\"
{reply_text}
\"\"\"
""".strip()

    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config={
            "temperature": 0.2,
            "response_mime_type": "application/json",
            "response_json_schema": GEMINI_REPLY_SCHEMA,
        },
    )

    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("Gemini returned empty output.")

    return json.loads(text)


def safe_int(value: str) -> int:
    try:
        return int((value or "").strip())
    except Exception:
        return 0


def draft_initial(args_ns) -> int:
    args = CommonArgs(
        tracker=Path(args_ns.tracker),
        credentials=Path(args_ns.credentials),
        token=Path(args_ns.token),
        email_column=args_ns.email_column,
        town=args_ns.town,
        checkin=args_ns.checkin,
        checkout=args_ns.checkout,
        guests=args_ns.guests,
        children=args_ns.children,
        sender_name=args_ns.sender_name,
        from_email=args_ns.from_email,
    )

    rows = load_csv(args.tracker)
    if not rows:
        print("Tracker CSV is empty.")
        return 1

    for row in rows:
        ensure_defaults(row)

    template = Path(args_ns.template_file).read_text(encoding="utf-8") if args_ns.template_file else DEFAULT_INITIAL_TEMPLATE
    subject = render_initial_subject(args)
    body = render_initial_body(args, template)

    service = None if args_ns.dry_run else get_gmail_service(args.credentials, args.token)

    seen_emails = set()
    created = 0

    for i, row in enumerate(rows, start=1):
        email = (row.get(args.email_column) or "").strip()
        normalized = email.lower()

        if not email:
            row["draft_status"] = "skipped_no_email"
            row["outreach_status"] = "blocked_no_email"
            continue

        if args_ns.only_missing and (row.get("draft_status") or "").strip():
            continue

        if normalized in seen_emails:
            row["draft_status"] = "skipped_duplicate_email"
            row["dedupe_status"] = "duplicate_email"
            row["dedupe_master_email"] = normalized
            row["outreach_status"] = "deduped_to_master"
            continue

        row["subject_line"] = subject

        if args_ns.dry_run:
            print("=" * 80)
            print(f"[{i}] TO: {email}")
            print(f"SUBJECT: {subject}\n")
            print(body)
            row["draft_status"] = "dry_run"
        else:
            result = create_draft(service, email, subject, body, args.from_email)
            row["draft_status"] = "draft_created"
            row["draft_id"] = result.get("id", "")
            msg = result.get("message", {})
            row["gmail_thread_id"] = msg.get("threadId", "")
            print(f"[{i}] Draft created for {email}")

        row["dedupe_status"] = "master"
        row["dedupe_master_email"] = normalized
        row["outreach_status"] = "draft_created"
        row["sent_status"] = "not_sent"
        row["response_status"] = row["response_status"] or "no_response_yet"
        row["quote_status"] = row["quote_status"] or "no_quote_yet"
        row["follow_up_status"] = row["follow_up_status"] or "not_needed_yet"

        seen_emails.add(normalized)
        created += 1
        if args_ns.limit and created >= args_ns.limit:
            break

    save_csv(args.tracker, rows)
    print(f"Processed {created} recipient(s).")
    return 0


def send_initial_drafts(args_ns) -> int:
    tracker = Path(args_ns.tracker)
    rows = load_csv(tracker)
    if not rows:
        print("Tracker CSV is empty.")
        return 1

    for row in rows:
        ensure_defaults(row)

    service = get_gmail_service(Path(args_ns.credentials), Path(args_ns.token))
    sent = 0
    failed = 0

    for i, row in enumerate(rows, start=1):
        draft_id = (row.get("draft_id") or "").strip()
        draft_status = (row.get("draft_status") or "").strip()
        if not draft_id or draft_status != "draft_created":
            continue

        if args_ns.dry_run:
            print(f"[{i}] Would send draft {draft_id}")
            continue

        try:
            result = send_draft(service, draft_id)
            row["sent_status"] = "sent"
            row["sent_at"] = iso_now()
            row["draft_status"] = "sent_from_draft"
            row["outreach_status"] = "sent"
            row["gmail_message_id"] = result.get("id", "")
            row["gmail_thread_id"] = result.get("threadId", row.get("gmail_thread_id", ""))
            print(f"[{i}] Sent draft {draft_id}")
            sent += 1
        except Exception as e:
            row["draft_status"] = "send_failed"
            row["outreach_status"] = "send_failed"
            row["response_summary"] = f"send error: {type(e).__name__}: {e}"
            print(f"[{i}] Failed to send draft {draft_id}: {e}")
            failed += 1

        if args_ns.limit and sent >= args_ns.limit:
            break

    save_csv(tracker, rows)
    print(f"Sent {sent} draft(s), failed {failed}.")
    return 0


def recover_sent_status(args_ns) -> int:
    tracker = Path(args_ns.tracker)
    rows = load_csv(tracker)
    if not rows:
        print("Tracker CSV is empty.")
        return 1

    for row in rows:
        ensure_defaults(row)

    service = get_gmail_service(Path(args_ns.credentials), Path(args_ns.token))
    recovered = 0

    for i, row in enumerate(rows, start=1):
        thread_id = (row.get("gmail_thread_id") or "").strip()
        sent_status = (row.get("sent_status") or "").strip()

        if sent_status == "sent":
            continue
        if not thread_id:
            continue

        try:
            thread = service.users().threads().get(
                userId="me",
                id=thread_id,
                format="metadata",
                metadataHeaders=["From", "Subject"],
            ).execute()
        except Exception as e:
            print(f"[{i}] Could not read thread {thread_id}: {e}")
            continue

        messages = thread.get("messages", [])
        sent_messages = [m for m in messages if "SENT" in set(m.get("labelIds", []))]

        if sent_messages:
            latest_sent = sent_messages[-1]
            row["sent_status"] = "sent"
            row["draft_status"] = "sent_from_draft"
            row["outreach_status"] = "sent"
            row["gmail_message_id"] = latest_sent.get("id", row.get("gmail_message_id", ""))

            internal_date_ms = latest_sent.get("internalDate")
            if internal_date_ms and not row.get("sent_at"):
                row["sent_at"] = datetime.fromtimestamp(
                    int(internal_date_ms) / 1000,
                    tz=timezone.utc
                ).replace(microsecond=0).isoformat()

            print(f"[{i}] Recovered sent status for thread {thread_id}")
            recovered += 1

    save_csv(tracker, rows)
    print(f"Recovered {recovered} sent row(s).")
    return 0


def sync_replies(args_ns) -> int:
    tracker = Path(args_ns.tracker)
    rows = load_csv(tracker)
    if not rows:
        print("Tracker CSV is empty.")
        return 1

    for row in rows:
        ensure_defaults(row)

    service = get_gmail_service(Path(args_ns.credentials), Path(args_ns.token))

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

    gemini_client = genai.Client(api_key=api_key)
    limiter = RateLimiter(rpm=args_ns.rpm)
    updated = 0

    for i, row in enumerate(rows, start=1):
        thread_id = (row.get("gmail_thread_id") or "").strip()
        sent_status = (row.get("sent_status") or "").strip().lower()

        if sent_status != "sent":
            if args_ns.verbose:
                print(f"[{i}] skipped: sent_status={sent_status!r}")
            continue

        latest_reply = {}
        matched_via = ""

        # 1) Primary path: thread-based match
        if thread_id:
            try:
                thread = service.users().threads().get(
                    userId="me",
                    id=thread_id,
                    format="metadata",
                    metadataHeaders=["From", "Subject"],
                ).execute()

                messages = thread.get("messages", [])
                if args_ns.verbose:
                    print(f"[{i}] thread {thread_id}: total_messages={len(messages)}")

                inbound = get_inbound_messages_from_thread(thread)
                if args_ns.verbose:
                    print(f"[{i}] inbound_messages={len(inbound)}")

                if inbound:
                    latest_reply = inbound[-1]
                    matched_via = "thread"
            except Exception as e:
                row["response_summary"] = f"thread read error: {type(e).__name__}: {e}"
                if args_ns.verbose:
                    print(f"[{i}] thread read failed for {thread_id}: {e}")

        # 2) Fallback path: sender-email search if thread path found nothing
        if not latest_reply:
            fallback_message, fallback_mode = find_reply_by_sender_fallback(
                service=service,
                row=row,
                verbose=args_ns.verbose,
            )
            if fallback_message:
                latest_reply = fallback_message
                matched_via = fallback_mode
                if args_ns.verbose:
                    print(f"[{i}] matched via sender fallback")

        if not latest_reply:
            if args_ns.verbose:
                print(f"[{i}] skipped: no reply found via thread or sender fallback")
            continue

        from_value, subject_value, snippet, received_at = extract_message_metadata(latest_reply)
        from_email = normalize_email_address(from_value)

        prev_reply_count = int((row.get("reply_count") or "0").strip() or "0")
        prev_received_at = (row.get("response_received_at") or "").strip()

        # For sender fallback, we may not know full reply count in thread, so be conservative
        inferred_reply_count = prev_reply_count + 1 if matched_via == "sender_fallback" and prev_received_at != received_at else max(prev_reply_count, 1)

        if prev_received_at == received_at and matched_via == (row.get("matched_via") or ""):
            if args_ns.verbose:
                print(f"[{i}] reply already synced")
            continue

        # Fetch full body
        full_text = ""
        try:
            if matched_via == "thread" and thread_id:
                _latest_full_message, full_text = get_latest_inbound_full_message(service, thread_id)
            else:
                payload = latest_reply.get("payload", {}) or {}
                full_text = extract_text_from_payload(payload)
        except Exception as e:
            row["quote_notes"] = f"full body fetch error: {type(e).__name__}: {e}"

        reply_text = (full_text or "").strip() or (snippet or "").strip()
        reply_text = strip_quoted_text(reply_text) or reply_text

        try:
            interpretation = call_with_backoff(
                lambda: interpret_reply_with_gemini(
                    client=gemini_client,
                    reply_text=reply_text,
                    town=args_ns.town,
                    checkin=args_ns.checkin,
                    checkout=args_ns.checkout,
                    guests=args_ns.guests,
                    children=args_ns.children,
                    model=args_ns.model,
                ),
                limiter=limiter,
                verbose=args_ns.verbose,
            )
        except Exception as e:
            quote_status, signal = classify_reply(snippet)
            interpretation = {
                "response_status": "reply_received",
                "quote_status": quote_status,
                "price_amount": "",
                "currency": "",
                "breakfast_included": "unknown",
                "cancellation_policy": "",
                "room_type": "",
                "kitchenette": "unknown",
                "separate_bedroom": "unknown",
                "needs_follow_up": False,
                "summary": f"Gemini fallback used. Snippet: {(snippet or '')[:180]}",
            }
            existing_notes = (row.get("quote_notes") or "").strip()
            err_note = f"Gemini error: {type(e).__name__}: {e}"
            row["quote_notes"] = f"{existing_notes} | {err_note}".strip(" |")
            row["reply_positive_signal"] = signal

        row["reply_count"] = str(inferred_reply_count if matched_via == "sender_fallback" else max(prev_reply_count, 1))
        if matched_via == "thread" and thread_id:
            try:
                thread_full = service.users().threads().get(
                    userId="me",
                    id=thread_id,
                    format="metadata",
                ).execute()
                inbound_count = len(get_inbound_messages_from_thread(thread_full))
                row["reply_count"] = str(inbound_count)
            except Exception:
                pass

        row["response_status"] = interpretation.get("response_status", "reply_received")
        row["response_received_at"] = received_at
        row["last_reply_from"] = from_value
        row["last_reply_from_email"] = from_email
        row["last_reply_subject"] = subject_value
        row["last_reply_snippet"] = snippet
        row["response_summary"] = interpretation.get("summary", "") or (snippet[:180] if snippet else "")
        row["outreach_status"] = "replied"
        row["matched_via"] = matched_via

        row["quote_status"] = interpretation.get("quote_status", "reply_received")
        row["quote_amount"] = interpretation.get("price_amount", "") or ""
        row["quote_currency"] = interpretation.get("currency", "") or ""
        row["quote_notes"] = interpretation.get("summary", "") or row.get("quote_notes", "")

        row["breakfast_included"] = interpretation.get("breakfast_included", "unknown")
        row["cancellation_policy"] = interpretation.get("cancellation_policy", "") or ""
        row["room_type"] = interpretation.get("room_type", "") or ""
        row["kitchenette"] = interpretation.get("kitchenette", "unknown")
        row["separate_bedroom"] = interpretation.get("separate_bedroom", "unknown")

        needs_follow_up = bool(interpretation.get("needs_follow_up", False))
        row["follow_up_status"] = "needs_review" if needs_follow_up else "not_needed_replied"

        quote_status = row["quote_status"]
        if quote_status in {"quote_received", "offer_received"}:
            row["reply_positive_signal"] = "positive"
        elif quote_status == "declined":
            row["reply_positive_signal"] = "negative"
        else:
            row["reply_positive_signal"] = row.get("reply_positive_signal", "") or "neutral"

        print(f"[{i}] Reply synced via {matched_via} -> {row['quote_status']}")
        updated += 1

        if args_ns.limit and updated >= args_ns.limit:
            break

    save_csv(tracker, rows)
    print(f"Updated {updated} row(s) from replies.")
    return 0

def draft_followups(args_ns) -> int:
    args = CommonArgs(
        tracker=Path(args_ns.tracker),
        credentials=Path(args_ns.credentials),
        token=Path(args_ns.token),
        email_column=args_ns.email_column,
        town=args_ns.town,
        checkin=args_ns.checkin,
        checkout=args_ns.checkout,
        guests=args_ns.guests,
        children=args_ns.children,
        sender_name=args_ns.sender_name,
        from_email=args_ns.from_email,
    )

    rows = load_csv(args.tracker)
    if not rows:
        print("Tracker CSV is empty.")
        return 1

    for row in rows:
        ensure_defaults(row)

    template = Path(args_ns.template_file).read_text(encoding="utf-8") if args_ns.template_file else DEFAULT_FOLLOWUP_TEMPLATE
    body = render_followup_body(args, template)

    service = None if args_ns.dry_run else get_gmail_service(args.credentials, args.token)
    created = 0

    for i, row in enumerate(rows, start=1):
        sent_status = (row.get("sent_status") or "").strip().lower()
        response_status = (row.get("response_status") or "").strip().lower()
        follow_up_status = (row.get("follow_up_status") or "").strip().lower()
        sent_at = parse_isoish_datetime(row.get("sent_at", ""))
        email = (row.get(args.email_column) or "").strip()
        thread_id = (row.get("gmail_thread_id") or "").strip()

        if sent_status != "sent":
            continue
        if response_status not in {"", "no_response_yet"}:
            continue
        if follow_up_status in {"draft_created", "sent", "not_needed_replied"}:
            continue
        if not sent_at or not email or not thread_id:
            continue

        due = sent_at + timedelta(days=args_ns.followup_after_days)
        row["follow_up_due_date"] = due.date().isoformat()
        if now_utc() < due:
            row["follow_up_status"] = "not_due_yet"
            continue

        if args_ns.dry_run:
            print("=" * 80)
            print(f"[{i}] FOLLOW-UP TO: {email}")
            print(body)
            row["follow_up_status"] = "dry_run"
            created += 1
            continue

        subject, in_reply_to, references = get_thread_reply_metadata(service, thread_id)
        result = create_draft(
            service=service,
            to_email=email,
            subject=subject,
            body=body,
            from_email=args.from_email,
            thread_id=thread_id,
            in_reply_to=in_reply_to,
            references=references,
        )
        row["follow_up_status"] = "draft_created"
        row["follow_up_draft_id"] = result.get("id", "")
        row["follow_up_draft_created_at"] = iso_now()
        print(f"[{i}] Follow-up draft created for {email}")
        created += 1

        if args_ns.limit and created >= args_ns.limit:
            break

    save_csv(args.tracker, rows)
    print(f"Created {created} follow-up draft(s).")
    return 0


def send_followup_drafts(args_ns) -> int:
    tracker = Path(args_ns.tracker)
    rows = load_csv(tracker)
    if not rows:
        print("Tracker CSV is empty.")
        return 1

    for row in rows:
        ensure_defaults(row)

    service = get_gmail_service(Path(args_ns.credentials), Path(args_ns.token))
    sent = 0

    for i, row in enumerate(rows, start=1):
        draft_id = (row.get("follow_up_draft_id") or "").strip()
        status = (row.get("follow_up_status") or "").strip()
        if not draft_id or status != "draft_created":
            continue

        if args_ns.dry_run:
            print(f"[{i}] Would send follow-up draft {draft_id}")
            continue

        send_draft(service, draft_id)
        row["follow_up_status"] = "sent"
        row["follow_up_sent_at"] = iso_now()
        print(f"[{i}] Sent follow-up draft {draft_id}")
        sent += 1

        if args_ns.limit and sent >= args_ns.limit:
            break

    save_csv(tracker, rows)
    print(f"Sent {sent} follow-up draft(s).")
    return 0


def dashboard(args_ns) -> int:
    tracker = Path(args_ns.tracker)
    rows = load_csv(tracker)
    if not rows:
        print("Tracker CSV is empty.")
        return 1

    for row in rows:
        ensure_defaults(row)

    total_rows = len(rows)
    unique_masters = sum(1 for r in rows if (r.get("dedupe_status") or "").strip() == "master")
    duplicate_rows = sum(1 for r in rows if (r.get("dedupe_status") or "").strip() == "duplicate_email")

    draft_created = sum(1 for r in rows if (r.get("draft_status") or "").strip() == "draft_created")
    draft_sent = sum(1 for r in rows if (r.get("draft_status") or "").strip() == "sent_from_draft")
    sent_count = sum(1 for r in rows if (r.get("sent_status") or "").strip() == "sent")

    replied_count = sum(1 for r in rows if (r.get("response_status") or "").strip() == "reply_received")
    no_response_count = sum(1 for r in rows if (r.get("response_status") or "").strip() == "no_response_yet")

    quote_received = sum(1 for r in rows if (r.get("quote_status") or "").strip() in {"quote_received", "offer_received"})
    declined = sum(1 for r in rows if (r.get("quote_status") or "").strip() == "declined")
    waitlist = sum(1 for r in rows if (r.get("quote_status") or "").strip() == "waitlist")
    needs_clarification = sum(1 for r in rows if (r.get("quote_status") or "").strip() == "needs_clarification")

    followup_draft_created = sum(1 for r in rows if (r.get("follow_up_status") or "").strip() == "draft_created")
    followup_sent = sum(1 for r in rows if (r.get("follow_up_status") or "").strip() == "sent")

    now = now_utc().date()
    followup_due_rows = []
    for r in rows:
        due_raw = (r.get("follow_up_due_date") or "").strip()
        follow_status = (r.get("follow_up_status") or "").strip().lower()
        response_status = (r.get("response_status") or "").strip().lower()

        if not due_raw:
            continue
        if response_status == "reply_received":
            continue
        if follow_status in {"draft_created", "sent", "not_needed_replied"}:
            continue

        try:
            due_date = datetime.strptime(due_raw, "%Y-%m-%d").date()
        except ValueError:
            continue

        if due_date <= now:
            followup_due_rows.append(r)

    total_replies = sum(safe_int(r.get("reply_count", "0")) for r in rows)

    print("=" * 72)
    print("HOTEL OUTREACH DASHBOARD")
    print("=" * 72)
    print(f"Tracker file:           {tracker}")
    print(f"Total rows:             {total_rows}")
    print(f"Unique recipients:      {unique_masters}")
    print(f"Duplicate rows:         {duplicate_rows}")
    print("-" * 72)
    print(f"Initial drafts ready:   {draft_created}")
    print(f"Initial drafts sent:    {draft_sent}")
    print(f"Sent emails:            {sent_count}")
    print("-" * 72)
    print(f"Rows with replies:      {replied_count}")
    print(f"Total reply messages:   {total_replies}")
    print(f"No response yet:        {no_response_count}")
    print("-" * 72)
    print(f"Quotes / offers:        {quote_received}")
    print(f"Declined / unavailable: {declined}")
    print(f"Waitlist:               {waitlist}")
    print(f"Needs clarification:    {needs_clarification}")
    print("-" * 72)
    print(f"Follow-up drafts ready: {followup_draft_created}")
    print(f"Follow-ups sent:        {followup_sent}")
    print(f"Follow-ups due now:     {len(followup_due_rows)}")
    print("=" * 72)

    def row_label(r: Dict[str, str]) -> str:
        name = (r.get("name") or "").strip() or "(no name)"
        email = (r.get(args_ns.email_column) or "").strip() or "(no email)"
        return f"{name} | {email}"

    if args_ns.show_due and followup_due_rows:
        print("\nFOLLOW-UPS DUE")
        print("-" * 72)
        for r in followup_due_rows[:args_ns.max_rows]:
            print(f"{r.get('follow_up_due_date', '')} | {row_label(r)}")

    if args_ns.show_quotes:
        quote_rows = [
            r for r in rows
            if (r.get("quote_status") or "").strip() in {"quote_received", "offer_received"}
        ]
        if quote_rows:
            print("\nQUOTES RECEIVED")
            print("-" * 72)
            for r in quote_rows[:args_ns.max_rows]:
                amount = (r.get("quote_amount") or "").strip()
                currency = (r.get("quote_currency") or "").strip()
                snippet = (r.get("last_reply_snippet") or "").strip()
                extra = f" | {amount} {currency}".strip()
                if extra == "|":
                    extra = ""
                print(f"{row_label(r)}{extra}")
                if snippet:
                    print(f"  {snippet[:160]}")

    if args_ns.show_replies:
        reply_rows = [
            r for r in rows
            if (r.get("response_status") or "").strip() == "reply_received"
        ]
        if reply_rows:
            print("\nLATEST REPLIES")
            print("-" * 72)
            sorted_reply_rows = sorted(
                reply_rows,
                key=lambda r: (r.get("response_received_at") or ""),
                reverse=True,
            )
            for r in sorted_reply_rows[:args_ns.max_rows]:
                received = (r.get("response_received_at") or "").strip()
                from_val = (r.get("last_reply_from") or "").strip()
                snippet = (r.get("last_reply_snippet") or "").strip()
                print(f"{received} | {row_label(r)}")
                if from_val:
                    print(f"  From: {from_val}")
                if snippet:
                    print(f"  {snippet[:160]}")

    return 0

import argparse

def build_parser():
    parser = argparse.ArgumentParser(description="Hotel outreach pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--tracker", required=True)
    common.add_argument("--credentials", default="credentials.json")
    common.add_argument("--token", default="token.json")
    common.add_argument("--verbose", action="store_true")
    common.add_argument("--limit", type=int, default=None)

    # draft-initial
    p = sub.add_parser("draft-initial", parents=[common])
    p.add_argument("--town", required=True)
    p.add_argument("--checkin", required=True)
    p.add_argument("--checkout", required=True)
    p.add_argument("--guests", required=True)
    p.add_argument("--children", required=True)
    p.add_argument("--sender-name", required=True)
    p.add_argument("--from-email", default=None)
    p.add_argument("--template-file", default=None)
    p.add_argument("--only-missing", action="store_true")
    p.add_argument("--dry-run", action="store_true")

    # send-drafts
    p = sub.add_parser("send-drafts", parents=[common])
    p.add_argument("--dry-run", action="store_true")

    # recover-sent
    sub.add_parser("recover-sent", parents=[common])

    # sync-replies
    p = sub.add_parser("sync-replies", parents=[common])
    p.add_argument("--model", default="gemini-3.1-flash-lite-preview")
    p.add_argument("--rpm", type=int, default=10)

    # draft-followups
    p = sub.add_parser("draft-followups", parents=[common])
    p.add_argument("--town", required=True)
    p.add_argument("--checkin", required=True)
    p.add_argument("--checkout", required=True)
    p.add_argument("--guests", required=True)
    p.add_argument("--children", required=True)
    p.add_argument("--sender-name", required=True)
    p.add_argument("--from-email", default=None)
    p.add_argument("--template-file", default=None)
    p.add_argument("--followup-after-days", type=int, default=4)
    p.add_argument("--dry-run", action="store_true")

    # send-followups
    p = sub.add_parser("send-followups", parents=[common])
    p.add_argument("--dry-run", action="store_true")

    # dashboard
    p = sub.add_parser("dashboard", parents=[common])
    p.add_argument("--show-due", action="store_true")
    p.add_argument("--show-quotes", action="store_true")
    p.add_argument("--show-replies", action="store_true")
    p.add_argument("--max-rows", type=int, default=10)

    return parser

def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "draft-initial":
        return draft_initial(args)

    elif args.command == "send-drafts":
        return send_initial_drafts(args)

    elif args.command == "sync-replies":
        return sync_replies(args)

    elif args.command == "dashboard":
        return dashboard(args)

    parser.error("Unknown command")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())