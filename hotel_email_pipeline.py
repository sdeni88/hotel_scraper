#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import email.utils
import json
import os
import random
import re
import sqlite3
import sys
import time
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, getaddresses
from pathlib import Path

from dotenv import load_dotenv
from filelock import Timeout
from google import genai
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

import hotel_offers as offers
from hotel_store import (
    SETTINGS,
    atomic_file,
    eligible,
    open_tracker,
    read_csv,
    register,
    settings,
    valid_email,
    write_csv,
)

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

{preferences}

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

Erwachsene: {guests}. Kinder: {children}. {preferences}

Falls Sie in diesem Zeitraum noch etwas Passendes frei haben, würde ich mich über eine kurze Rückmeldung mit Preis und verfügbaren Optionen sehr freuen.

Vielen Dank im Voraus.

Mit freundlichen Grüßen
{sender_name}
"""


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


def extract_message_metadata(message: dict) -> tuple[str, str, str, str]:
    payload = message.get("payload", {}) or {}
    headers = payload.get("headers", []) or []

    from_value = get_message_header(headers, "From")
    subject_value = get_message_header(headers, "Subject")
    snippet = message.get("snippet", "")

    internal_date_ms = message.get("internalDate")
    received_at = ""
    if internal_date_ms:
        received_at = (
            datetime.fromtimestamp(int(internal_date_ms) / 1000, tz=UTC)
            .replace(microsecond=0)
            .isoformat()
        )

    return from_value, subject_value, snippet, received_at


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

            delay = min(90, (2**attempt) + random.uniform(0.5, 1.5))
            if verbose:
                print(f"Retryable error, sleeping {delay:.1f}s")
            time.sleep(delay)


def now_utc() -> datetime:
    return datetime.now(UTC)


def iso_now() -> str:
    return now_utc().replace(microsecond=0).isoformat()


def format_german_date(value: str) -> str:
    dt = datetime.strptime(value, "%Y-%m-%d")
    return f"{dt.day}. {GERMAN_MONTHS[dt.month]} {dt.year}"


def format_short_german_date(value: str) -> str:
    dt = datetime.strptime(value, "%Y-%m-%d")
    return f"{dt.day}. {GERMAN_MONTHS[dt.month]}"


def parse_isoish_datetime(value: str) -> datetime | None:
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
                return dt.replace(tzinfo=UTC)
            return dt
        except ValueError:
            pass
    return None


def get_gmail_service(credentials_path: Path, token_path: Path, interactive=True):
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not interactive:
                raise ValueError("Gmail sign-in needed. Authorize interactively first.")
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            creds = flow.run_local_server(port=0)
        with atomic_file(token_path) as f:
            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


def build_email_message(
    to_email: str,
    subject: str,
    body: str,
    from_email: str | None = None,
    thread_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    message_id: str | None = None,
) -> dict:
    msg = EmailMessage()
    msg["To"] = to_email
    if message_id:
        msg["Message-ID"] = message_id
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
    from_email: str | None = None,
    thread_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    message_id: str | None = None,
) -> dict:
    payload = build_email_message(
        to_email=to_email,
        subject=subject,
        body=body,
        from_email=from_email,
        thread_id=thread_id,
        in_reply_to=in_reply_to,
        references=references,
        message_id=message_id,
    )
    return service.users().drafts().create(userId="me", body={"message": payload}).execute()


def send_draft(service, draft_id: str) -> dict:
    return service.users().drafts().send(userId="me", body={"id": draft_id}).execute()


def get_message_header(headers: list[dict[str, str]], name: str) -> str:
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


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
    if payload.get("filename"):
        return ""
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
            if mime_type == "multipart/alternative" and part.get("mimeType") == "text/plain":
                return part_text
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


EN_INITIAL = """Dear reservations team,

Do you have availability in {town} from {checkin} to {checkout}?
Adults: {guests}. Children: {children}.
{preferences}

Please include room options, total stay cost, breakfast and cancellation terms.

Thank you,
{sender_name}"""
EN_FOLLOWUP = """Dear reservations team,

Could you please confirm availability and price from {checkin} to {checkout}?
Adults: {guests}. Children: {children}. {preferences}

Thank you,
{sender_name}"""


def render(config, row, kind, template=None):
    german = config["language"] == "de"
    values = dict(
        config,
        checkin_de=format_german_date(config["checkin"]),
        checkout_de=format_german_date(config["checkout"]),
        checkin_short=format_short_german_date(config["checkin"]),
        checkout_full=format_german_date(config["checkout"]),
        child_age=config["children"],
        hotel=row.get("canonical_name") or row.get("name", ""),
    )
    if not values["preferences"]:
        values["preferences"] = (
            "Wir bevorzugen eine familienfreundliche Unterkunft mit Küchenzeile und separatem Schlafzimmer."
            if german
            else "We prefer a family room or apartment with a kitchenette and separate bedroom."
        )
    subject = DEFAULT_SUBJECT if german else "Availability enquiry – {checkin} to {checkout}"
    if kind == "initial":
        default = DEFAULT_INITIAL_TEMPLATE if german else EN_INITIAL
    elif kind == "follow_up":
        default = DEFAULT_FOLLOWUP_TEMPLATE if german else EN_FOLLOWUP
    else:
        values["questions"] = ", ".join(offers.questions(row, config["language"]))
        default = (
            "Vielen Dank für Ihr Angebot. Könnten Sie bitte folgende Punkte bestätigen?"
            "\n\n{questions}\n\nMit freundlichen Grüßen\n{sender_name}"
            if german
            else "Thank you for your offer. Could you please confirm the following?"
            "\n\n{questions}\n\nKind regards,\n{sender_name}"
        )
    return subject.format(**values), (template or default).format(**values)


def header(message, name):
    return get_message_header(message.get("payload", {}).get("headers", []), name)


def get_thread(service, thread_id):
    return (
        service.users()
        .threads()
        .get(
            userId="me",
            id=thread_id,
            format="metadata",
            metadataHeaders=[
                "Subject",
                "From",
                "To",
                "Message-ID",
                "In-Reply-To",
                "References",
                "Auto-Submitted",
            ],
        )
        .execute()["messages"]
    )


def inbound(message):
    return not {"SENT", "DRAFT"}.intersection(message.get("labelIds", []))


def sent_time(row):
    return parse_isoish_datetime(row.get("sent_at", ""))


def received_ms(message):
    return int(message["internalDate"])


def sender_messages(service, row):
    sent = sent_time(row)
    if not sent or not valid_email(row["email"]):
        raise ValueError("Check original recipient and sent time")
    query = f"from:{row['email']} after:{int(sent.timestamp()) - 1} -in:sent -in:drafts"
    messages = service.users().messages()
    page = messages.list(userId="me", q=query, maxResults=50).execute()
    if page.get("nextPageToken"):
        raise ValueError("Too many sender matches. Check this conversation manually.")
    matches = []
    for item in page.get("messages", []):
        message = messages.get(
            userId="me",
            id=item["id"],
            format="metadata",
            metadataHeaders=["Subject", "From", "In-Reply-To", "References", "Auto-Submitted"],
        ).execute()
        if (
            inbound(message)
            and received_ms(message) >= int(sent.timestamp() * 1000)
            and normalize_email_address(header(message, "From")) == row["email"]
        ):
            matches.append(message)
    return matches


def conversation(service, row):
    if row.get("draft_to") and row["draft_to"] != row["email"]:
        raise ValueError("Original recipient changed. Check tracker.")
    if not row.get("gmail_thread_id") or not sent_time(row):
        raise ValueError("Missing Gmail thread or sent timestamp")
    messages = get_thread(service, row["gmail_thread_id"])
    since = int(sent_time(row).timestamp() * 1000)
    replies = {m["id"]: (m, "thread") for m in messages if inbound(m) and received_ms(m) >= since}
    ambiguous = []
    original = next((m for m in messages if m["id"] == row.get("gmail_message_id")), {})
    reference = header(original, "Message-ID")
    if not original or "SENT" not in original.get("labelIds", []):
        raise ValueError("Original sent message missing from thread")
    for m in sender_messages(service, row):
        if m["id"] in replies:
            continue
        refs = (header(m, "In-Reply-To") + " " + header(m, "References")).split()
        if (reference and reference in refs) or m["id"] in row.get(
            "approved_reply_ids", ""
        ).split():
            replies[m["id"]] = (m, "sender_fallback")
        else:
            if m["id"] not in row.get("ignored_reply_ids", "").split():
                ambiguous.append(m["id"])
    return (
        messages,
        sorted(replies.values(), key=lambda pair: received_ms(pair[0])),
        sorted(ambiguous),
    )


def field(kind, suffix):
    return ("" if kind == "initial" else kind + "_") + suffix


def status_key(kind):
    return "draft_status" if kind == "initial" else kind + "_status"


def has_initial(row):
    return bool(
        row.get("draft_id")
        or row.get("sent_at")
        or row.get("gmail_message_id")
        or row.get("sent_status") == "sent"
        or row.get("response_status") == "reply_received"
        or row.get("draft_status")
        in {"creating", "sending", "draft_created", "sent_from_draft", "send_failed"}
    )


def due(row, days):
    date_sent = sent_time(row)
    if date_sent:
        return date_sent + timedelta(days=days)
    return None


def retire_clarification(row, latest_reply_id):
    """Keep earlier drafts for audit, without blocking a different parent reply."""
    parent = row.get("clarification_parent_id")
    status = row.get("clarification_status")
    if not parent or not latest_reply_id or parent == latest_reply_id:
        return
    # Uncertain Gmail writes must still go through recovery first.
    if status not in {"draft_created", "cancelled", "sent"}:
        return
    history = json.loads(row.get("previous_clarifications_json") or "[]")
    previous = {
        key.removeprefix("clarification_"): row.pop(key)
        for key in list(row)
        if key.startswith("clarification_")
    }
    if status == "draft_created":
        previous["status"] = "cancelled"
    history.append(previous)
    row["previous_clarifications_json"] = json.dumps(history)


def ready(row, kind, days):
    if not eligible(row):
        return False
    if kind == "initial":
        return not has_initial(row)
    if row.get("sent_status") != "sent" or row.get("ambiguous_replies"):
        return False
    if row.get(field(kind, "draft_id")) or row.get(status_key(kind)) in {
        "creating",
        "sending",
        "sent",
        "cancelled",
    }:
        return False
    if kind == "follow_up":
        when = due(row, days)
        return bool(
            when and now_utc() >= when and row.get("response_status", "") in {"", "no_response_yet"}
        )
    return bool(
        row.get("quote_status") in {"quote_received", "offer_received"}
        and not row.get("interpretation_error")
        and offers.questions(row, "en")
        and row.get("last_reply_id")
    )


def reply_target(service, row, kind):
    messages, replies, ambiguous = conversation(service, row)
    if ambiguous:
        raise ValueError("Unmatched sender mail. Sync and check before contacting.")
    if kind == "follow_up":
        if replies:
            raise ValueError("A reply arrived. Sync before following up.")
        target = next(m for m in messages if m["id"] == row["gmail_message_id"])
    else:
        if not replies or replies[-1][0]["id"] != row["last_reply_id"]:
            raise ValueError("The reply changed. Sync before asking for clarification.")
        target = replies[-1][0]
    thread = (
        messages
        if target["threadId"] == row["gmail_thread_id"]
        else get_thread(service, target["threadId"])
    )
    if any(
        "SENT" in m.get("labelIds", [])
        and m["id"] != target["id"]
        and received_ms(m) >= received_ms(target)
        for m in thread
    ):
        raise ValueError("Another outgoing message was sent. Check the conversation.")
    if not header(target, "Message-ID") or not header(target, "Subject"):
        raise ValueError("Thread is missing subject or Message-ID")
    return target


def draft(service, tracker, row, kind, template, dry_run):
    config = tracker.config
    subject, body = render(config, row, kind, template)
    extra = {}
    if dry_run:
        print(f"Preview for {row['email']}\n{subject}\n{body}")
        return
    if kind != "initial":
        target = reply_target(service, row, kind)
        message_id = header(target, "Message-ID")
        subject = header(target, "Subject")
        extra = dict(
            thread_id=target["threadId"],
            in_reply_to=message_id,
            references=(header(target, "References") + " " + message_id).strip(),
        )
        row[field(kind, "parent_id")] = target["id"]
        row[field(kind, "thread_id")] = target["threadId"]
    rfc = f"<{uuid.uuid4().hex}@hotel-outreach.local>"
    row[status_key(kind)] = "creating"
    row[field(kind, "draft_to")] = row["email"]
    row[field(kind, "draft_subject")] = subject
    row[field(kind, "draft_rfc")] = rfc
    row[field(kind, "draft_created_at")] = iso_now()
    tracker.save(row)
    result = create_draft(
        service, row["email"], subject, body, config["from_email"] or None, message_id=rfc, **extra
    )
    row[field(kind, "draft_id")] = result["id"]
    row[status_key(kind)] = "draft_created"
    if kind == "initial":
        row.update(
            gmail_thread_id=result["message"].get("threadId", ""),
            subject_line=subject,
            outreach_status="draft_created",
            dedupe_status="master",
            sent_status="not_sent",
        )
    tracker.save(row)


def mark_sent(row, kind, sent):
    stamp = (
        datetime.fromtimestamp(received_ms(sent) / 1000, tz=UTC).isoformat()
        if sent.get("internalDate")
        else iso_now()
    )
    if kind == "initial":
        row.update(
            sent_status="sent",
            draft_status="sent_from_draft",
            sent_at=stamp,
            outreach_status="sent",
            gmail_thread_id=sent["threadId"],
            gmail_message_id=sent["id"],
            response_status="no_response_yet",
            quote_status="no_quote_yet",
        )
    else:
        row[status_key(kind)] = "sent"
        row[field(kind, "sent_at")] = stamp
        row[field(kind, "message_id")] = sent["id"]


def check_recipient(message, row, kind):
    headers = message["payload"]["headers"]
    tos = [h["value"] for h in headers if h["name"].lower() == "to"]
    recipients = [address.lower() for _, address in getaddresses(tos)]
    if (
        recipients != [row["email"]]
        or any(h["name"].lower() in {"cc", "bcc"} for h in headers)
        or row.get(field(kind, "draft_to"), row["email"]) != row["email"]
    ):
        raise ValueError("Draft recipient changed or contains extra recipients")
    subject = row.get(field(kind, "draft_subject")) or row.get("subject_line")
    if not subject or header(message, "Subject") != subject:
        raise ValueError("Draft subject changed. Check trip and Gmail draft.")


def send(service, tracker, row, kind, dry_run):
    draft_id = row[field(kind, "draft_id")]
    if dry_run:
        print(f"Would send {kind} draft {draft_id} to {row['email']}")
        return
    message = (
        service.users().drafts().get(userId="me", id=draft_id, format="full").execute()["message"]
    )
    check_recipient(message, row, kind)
    if kind != "initial":
        if row.get("ambiguous_replies") or (
            kind == "follow_up" and row.get("response_status") not in {"", None, "no_response_yet"}
        ):
            raise ValueError("Stale follow-up draft")
        current = reply_target(service, row, kind)
        if (
            current["id"] != row.get(field(kind, "parent_id"))
            or message.get("threadId") != current["threadId"]
        ):
            raise ValueError("Draft no longer targets the current message")
    row[status_key(kind)] = "sending"
    tracker.save(row)
    sent = send_draft(service, draft_id)
    mark_sent(row, kind, sent)
    tracker.save(row)


def recover(service, tracker, row):
    changed = False
    for kind in ("initial", "follow_up", "clarification"):
        state = row.get(status_key(kind))
        if state not in {"creating", "draft_created", "sending", "send_failed"}:
            continue
        thread_id = row.get("gmail_thread_id" if kind == "initial" else field(kind, "thread_id"))
        rfc = row.get(field(kind, "draft_rfc"))
        candidates = []
        if thread_id:
            try:
                candidates = get_thread(service, thread_id)
            except Exception as exc:
                if getattr(getattr(exc, "resp", None), "status", None) != 404:
                    raise
        if rfc:
            api = service.users().messages()
            found = api.list(userId="me", q="in:sent rfc822msgid:" + rfc.strip("<>")).execute()
            for item in found.get("messages", []):
                candidates.append(api.get(userId="me", id=item["id"], format="metadata").execute())
        for message in candidates:
            if "SENT" not in message.get("labelIds", []):
                continue
            if rfc and header(message, "Message-ID") != rfc:
                continue
            if not rfc and kind != "initial":
                continue
            check_recipient(message, row, kind)
            mark_sent(row, kind, message)
            tracker.save(row)
            changed = True
            break
        else:
            if state == "creating" and rfc:
                api = service.users().drafts()
                found = api.list(userId="me", q="rfc822msgid:" + rfc.strip("<>")).execute()
                if len(found.get("drafts", [])) == 1:
                    draft_id = found["drafts"][0]["id"]
                    message = api.get(userId="me", id=draft_id, format="full").execute()["message"]
                    check_recipient(message, row, kind)
                    if header(message, "Message-ID") == rfc:
                        row[field(kind, "draft_id")] = draft_id
                        row[status_key(kind)] = "draft_created"
                        if kind == "initial":
                            row["gmail_thread_id"] = message["threadId"]
                        tracker.save(row)
                        changed = True
    return changed


def sync(service, tracker, row, args, client, limiter):
    _, replies, ambiguous = conversation(service, row)
    ignored = set(row.get("ignored_reply_ids", "").split())
    ambiguous = [mid for mid in ambiguous if mid not in ignored]
    acceptance_changed = args.ignore_reply_id in ambiguous or args.accept_reply_id in ambiguous
    if args.ignore_reply_id in ambiguous:
        ignored.add(args.ignore_reply_id)
        ambiguous.remove(args.ignore_reply_id)
        row["ignored_reply_ids"] = " ".join(sorted(ignored))
    if args.accept_reply_id in ambiguous:
        accepted = args.accept_reply_id
        row["approved_reply_ids"] = (row.get("approved_reply_ids", "") + " " + accepted).strip()
        _, replies, ambiguous = conversation(service, row)
        ambiguous = [mid for mid in ambiguous if mid not in ignored]
    changed = False
    if row.get("ambiguous_replies", "") != " ".join(ambiguous) or acceptance_changed:
        row["ambiguous_replies"] = " ".join(ambiguous)
        tracker.save(row)
        changed = True
    if ambiguous:
        print(f"{row['email']} • review possible new threads: {', '.join(ambiguous)}")
    seen = set(row.get("synced_ids", "").split())
    errors = set(row.get("failed_ids", "").split())
    for meta, via in replies:
        mid = meta["id"]
        if args.message_id and mid != args.message_id:
            continue
        if mid in seen and not args.message_id and not (mid in errors and client is not None):
            continue
        message = service.users().messages().get(userId="me", id=mid, format="full").execute()
        if not inbound(message) or message["id"] != mid:
            raise ValueError("Unexpected message returned by Gmail")
        sender, subject, snippet, received = extract_message_metadata(message)
        text = extract_text_from_payload(message["payload"])
        text = strip_quoted_text(text) or snippet
        issues = []
        if args.pdf:
            pdfs, issues = offers.attachments(service, message)
            text += "".join("\nAttached quotation:\n" + pdf for pdf in pdfs)
        if args.quote_url:
            text += "\nSelected quotation:\n" + offers.linked_text(args.quote_url)
        if len(text) > offers.MAX_TEXT:
            issues.append("Long message truncated")
        error = ""
        automated = header(message, "Auto-Submitted").lower() not in ("", "no") or (
            normalize_email_address(sender).split("@")[0] in {"mailer-daemon", "postmaster"}
        )
        if automated or not client or not text.strip():
            error = "Automated message" if automated else "Manual interpretation required"
            result = offers.fallback(text)
        else:
            try:
                result = call_with_backoff(
                    lambda text=text: offers.interpret(client, args.model, tracker.config, text),
                    limiter,
                    verbose=args.verbose,
                )
            except Exception as exc:
                error = f"Model error ({type(exc).__name__})"
                result = offers.fallback(text)
        if error and not automated and not args.manual:
            errors.add(mid)
        else:
            errors.discard(mid)
        seen.add(mid)
        notes = " | ".join(x for x in [error, *issues] if x)
        if notes:
            print(f"{mid} • {notes}")
        options = result["offers"]
        if issues:
            for option in options:
                option.update(review_reason=notes, stay_total="")
        record = dict(
            result,
            id=mid,
            received=received,
            sender=sender,
            subject=subject,
            matched_via=via,
            interpretation_error=notes,
        )
        row.update(
            synced_ids=" ".join(sorted(seen)),
            failed_ids=" ".join(sorted(errors)),
            reply_count=str(len(seen)),
        )
        if received_ms(meta) >= int(row.get("latest_received_ms") or 0):
            retire_clarification(row, mid)
            if row.get("last_reply_id") != mid and row.get("follow_up_status") == "draft_created":
                row["follow_up_status"] = "cancelled"
            top = options[0] if options else {}
            row.update(
                last_reply_id=mid,
                latest_received_ms=str(received_ms(meta)),
                last_reply_from=sender,
                last_reply_from_email=normalize_email_address(sender),
                last_reply_subject=subject,
                last_reply_snippet=snippet[:250],
                matched_via=via,
                response_status="reply_received",
                response_received_at=received,
                outreach_status="replied",
                quote_status=result["quote_status"],
                quote_amount=top.get("stay_total", ""),
                quote_currency=top.get("currency", ""),
                response_summary=result["summary"],
                interpretation_error=notes,
                offers_json=json.dumps(options, ensure_ascii=False),
                needs_review="yes"
                if notes or result["needs_follow_up"] or any(x["review_reason"] for x in options)
                else "no",
            )
            for key in (
                "breakfast_included",
                "room_type",
                "separate_bedroom",
                "kitchenette",
                "cancellation_policy",
            ):
                row[key] = top.get(key, "")
        tracker.save(row, record)
        print(f"Synced {mid}: {result['quote_status']} ({len(options)} options)")
        changed = True
    return changed


def dashboard(rows, args):
    sent = [r for r in rows if r.get("sent_status") == "sent"]
    replies = [r for r in sent if r.get("response_status") == "reply_received"]
    pending = [r for r in rows if r.get("draft_status") == "draft_created"]
    overdue = [r for r in sent if ready(r, "follow_up", args.followup_after_days)]
    quotes = [r for r in replies if r.get("quote_status") in {"quote_received", "offer_received"}]
    print(
        f"{len(rows)} properties · {len(pending)} drafts · {len(sent)} sent · "
        f"{len(replies)} replied · {len(sent) - len(replies)} unanswered · {len(quotes)} offers · "
        f"{len(overdue)} follow-ups due"
    )
    for title, enabled, group in [
        ("Due", args.show_due, overdue),
        ("Offers", args.show_quotes, quotes),
        ("Replies", args.show_replies, replies),
    ]:
        if enabled:
            print(title)
            for row in group[: args.max_rows]:
                print(
                    row.get("canonical_name") or row.get("name"),
                    row["email"],
                    row.get("response_summary", ""),
                    row.get("ambiguous_replies", ""),
                )
                if title == "Offers":
                    for option in json.loads(row.get("offers_json") or "[]"):
                        print(
                            option["room_type"],
                            option["stay_total"] or "Check total",
                            option["currency"],
                        )


DRAFTS = {
    "draft-initial": "initial",
    "draft-followups": "follow_up",
    "draft-clarifications": "clarification",
}
SENDS = {
    "send-drafts": "initial",
    "send-followups": "follow_up",
    "send-clarifications": "clarification",
}


def configure(tracker, args):
    given = {k: getattr(args, k) for k in SETTINGS if getattr(args, k) is not None}
    if tracker.config and any(str(tracker.config[k]) != v for k, v in given.items()):
        raise ValueError("Trip settings have changed. Start a new tracker or trip.")
    if not tracker.config:
        tracker.config = settings(given)


def execute(tracker, args):
    rows = tracker.working
    command = args.command
    if command == "dashboard":
        dashboard(rows, args)
        return 0
    if command == "export":
        if args.output.resolve() == tracker.path or args.output.exists():
            raise ValueError("Choose a new export filename")
        write_csv(args.output, rows)
        return 0
    if command in DRAFTS or command == "sync-replies" or (command in SENDS and tracker.config):
        configure(tracker, args)
    if (
        command in SENDS
        and tracker.config
        and tracker.config["checkin"] < now_utc().date().isoformat()
    ):
        raise ValueError("Refusing to send for a past stay")
    template = (
        args.template_file.read_text(encoding="utf-8")
        if getattr(args, "template_file", None)
        else None
    )
    service = None
    client = None
    limiter = None
    if command == "sync-replies" and not args.manual:
        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise ValueError("Missing GEMINI_API_KEY. Use --manual for an explicit no-model sync.")
        client = genai.Client(api_key=key)
        limiter = RateLimiter(args.rpm)
    reserved = {r["email"] for r in rows if has_initial(r)}
    sent = {
        r["email"]
        for r in rows
        if r.get("sent_status") == "sent" or r.get("draft_status") == "sending" or r.get("sent_at")
    }
    processed = failures = 0
    for row in rows:
        kind = DRAFTS.get(command) or SENDS.get(command)
        if command in DRAFTS:
            if kind == "clarification":
                # Also handle prior versions' cancelled drafts and later recoveries.
                retire_clarification(row, row.get("last_reply_id"))
            if not ready(row, kind, args.followup_after_days):
                continue
            if kind == "initial":
                if row["email"] in reserved:
                    continue
                reserved.add(row["email"])
        elif command in SENDS:
            if not row.get(field(kind, "draft_id")) or row.get(status_key(kind)) != "draft_created":
                continue
            if not eligible(row):
                continue
            if kind == "initial":
                if row["email"] in sent:
                    continue
                sent.add(row["email"])
            elif row.get("sent_status") != "sent":
                continue
        elif command == "sync-replies" and row.get("sent_status") != "sent":
            continue
        if not args.dry_run and service is None:
            service = get_gmail_service(args.credentials, args.token, not args.non_interactive)
        try:
            if command in DRAFTS:
                draft(service, tracker, row, kind, template, args.dry_run)
            elif command in SENDS:
                send(service, tracker, row, kind, args.dry_run)
            elif command == "sync-replies":
                if not sync(service, tracker, row, args, client, limiter):
                    continue
            elif command == "recover-sent":
                if not recover(service, tracker, row):
                    continue
            processed += 1
        except (OSError, sqlite3.Error):
            raise
        except Exception as exc:
            failures += 1
            msg = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            print(f"{row['email']} • {command} needs attention: {msg}", file=sys.stderr)
        if args.limit and processed + failures >= args.limit:
            break
    print(f"{command}: {processed} processed, {failures} errors")
    if command == "sync-replies" and args.message_id and not processed:
        print("No matching reply processed", file=sys.stderr)
        failures += 1
    if command == "sync-replies" and any(r.get("failed_ids") for r in rows) and not args.manual:
        print("Unresolved interpretation errors. A later sync will retry.", file=sys.stderr)
        failures += 1
    return int(bool(failures))


def positive(s):
    if int(s) <= 0:
        raise argparse.ArgumentTypeError("Must be positive")
    return int(s)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Hotel outreach. Drafts and sending are separate actions."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init-trip")
    init.add_argument("--db", type=Path, required=True)
    init.add_argument("--trip", required=True)
    init.add_argument("--input", type=Path, action="append", required=True)
    init.add_argument("--config", type=Path, required=True)
    common = argparse.ArgumentParser(add_help=False)
    source = common.add_mutually_exclusive_group(required=True)
    source.add_argument("--tracker", type=Path)
    source.add_argument("--db", type=Path)
    common.add_argument("--trip")
    common.add_argument("--email-column", default="email")
    common.add_argument("--credentials", type=Path, default=Path("credentials.json"))
    common.add_argument("--token", type=Path, default=Path("token.json"))
    common.add_argument("--verbose", action="store_true")
    common.add_argument("--non-interactive", action="store_true")
    common.add_argument("--limit", type=positive)
    common.add_argument("--followup-after-days", type=positive, default=4)
    for k in SETTINGS:
        common.add_argument("--" + k.replace("_", "-"))
    parser.set_defaults(dry_run=False)
    for name in (*DRAFTS, *SENDS):
        p = sub.add_parser(name, parents=[common])
        p.add_argument("--dry-run", action="store_true")
        if name in DRAFTS:
            p.add_argument("--template-file", type=Path)
            p.add_argument(
                "--only-missing", action="store_true", help="Compatibility flag. Always enabled."
            )
    sub.add_parser("recover-sent", parents=[common])
    p = sub.add_parser("sync-replies", parents=[common])
    p.add_argument(
        "--model", default=os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite-preview")
    )
    p.add_argument("--rpm", type=positive, default=10)
    p.add_argument("--manual", action="store_true", help="Do not submit content to Gemini")
    p.add_argument("--pdf", action="store_true", help="Include text from PDF attachments")
    p.add_argument("--message-id", help="Reprocess this matched Gmail message")
    p.add_argument("--quote-url", help="Explicit HTTPS quotation for --message-id")
    choices = p.add_mutually_exclusive_group()
    choices.add_argument("--accept-reply-id", help="Confirm this new thread belongs to this trip")
    choices.add_argument("--ignore-reply-id", help="Dismiss this new thread")
    p = sub.add_parser("dashboard", parents=[common])
    p.add_argument("--show-due", action="store_true")
    p.add_argument("--show-quotes", action="store_true")
    p.add_argument("--show-replies", action="store_true")
    p.add_argument("--max-rows", type=positive, default=10)
    p = sub.add_parser("export", parents=[common])
    p.add_argument("--output", type=Path, required=True)
    return parser


def main(argv=None):
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init-trip":
            rows = [r for path in args.input for r in read_csv(path)]
            if any(has_initial(r) for r in rows):
                raise ValueError(
                    "Keep live trackers in CSV mode. Import only fresh property lists."
                )
            config = json.loads(args.config.read_text(encoding="utf-8"))
            register(args.db, args.trip, config, rows)
            print(f"Imported {len(rows)} listings into {args.trip}")
            return 0
        if getattr(args, "quote_url", None) and not args.message_id:
            parser.error("--quote-url requires --message-id")
        readonly = args.dry_run or args.command in {"dashboard", "export"}
        with open_tracker(args, readonly) as tracker:
            return execute(tracker, args)
    except (Timeout, OSError, ValueError, sqlite3.Error) as exc:
        print(f"Cannot run {args.command}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
