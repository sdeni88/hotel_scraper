import base64
import json
from contextlib import closing
from datetime import UTC, datetime
from email import message_from_bytes, policy
from unittest.mock import MagicMock

import pytest

import hotel_email_pipeline as cli
import hotel_store as store

ORIGINAL_GMAIL = cli.get_gmail_service
STAMP = 1700000000000


def message(mid, labels, body="", thread="thread1", **headers):
    headers.setdefault("Subject", "Request")
    headers.setdefault("From", "info@snow.test")
    headers.setdefault("Message-ID", f"<{mid}@example.test>")
    return {
        "id": mid,
        "threadId": thread,
        "labelIds": labels,
        "internalDate": str(STAMP + (0 if "SENT" in labels else 60000)),
        "snippet": body,
        "payload": {
            "mimeType": "text/plain",
            "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
            "headers": [{"name": k, "value": v} for k, v in headers.items()],
        },
    }


def original():
    return message("m1", ["SENT"], To="info@snow.test")


def sent(hotel):
    return dict(
        hotel,
        sent_status="sent",
        draft_status="sent_from_draft",
        sent_at=datetime.fromtimestamp(STAMP / 1000, UTC).isoformat(),
        gmail_message_id="m1",
        gmail_thread_id="thread1",
        response_status="no_response_yet",
    )


def draft_result(gmail):
    api = gmail.users().drafts()
    api.create.return_value.execute.return_value = {"id": "d1", "message": {"threadId": "thread1"}}
    api.send.return_value.execute.return_value = original()
    return api


def setup_thread(gmail, *replies):
    gmail.users().threads().get.return_value.execute.return_value = {
        "messages": [original(), *replies]
    }
    lookup = {r["id"]: r for r in replies}
    gmail.users().messages().get.side_effect = lambda **kw: MagicMock(
        execute=lambda: lookup[kw["id"]]
    )


def model(monkeypatch, option):
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    client = MagicMock()
    monkeypatch.setattr(cli.genai, "Client", lambda **kwargs: client)
    client.models.generate_content.return_value.text = json.dumps(
        {
            "quote_status": "quote_received",
            "summary": "Two options",
            "needs_follow_up": False,
            "offers": [option, dict(option, room_type="North", fees="unknown")],
        }
    )
    return client.models.generate_content


@pytest.fixture
def csv_args(tmp_path, hotel, config):
    path = tmp_path / "list.csv"
    store.write_csv(path, [sent(hotel)])
    opts = ["--tracker", str(path)]
    for k, v in config.items():
        opts.extend(["--" + k.replace("_", "-"), v])
    return path, opts


def test_csv_dry_runs_are_readonly_and_need_no_oauth(tmp_path, config, hotel, capsys):
    path = tmp_path / "tracker.csv"
    store.write_csv(path, [hotel, sent(dict(hotel, email="other@snow.test"))])
    before = path.read_bytes()
    opts = ["--tracker", str(path), "--dry-run"]
    for k, v in config.items():
        opts.extend(["--" + k.replace("_", "-"), v])
    for command in (*cli.DRAFTS, *cli.SENDS):
        assert cli.main([command, *opts]) == 0
        assert path.read_bytes() == before
    assert "Erwachsene: 3" in capsys.readouterr().out


def test_sqlite_flow_and_history(tmp_path, gmail, monkeypatch, config, hotel, option, capsys):
    hotels = tmp_path / "new.csv"
    db = tmp_path / "db.sqlite"
    cfg = tmp_path / "trip.json"
    cfg.write_text(json.dumps(config))
    store.write_csv(hotels, [hotel, dict(hotel, id="placeB", canonical_name="Snow II")])
    opts = ["--db", str(db), "--trip", "t1"]
    init = ["init-trip", *opts, "--config", str(cfg), "--input", str(hotels)]
    assert cli.main(init) == 0
    api = draft_result(gmail)
    assert cli.main(["draft-initial", *opts, "--limit", "1"]) == 0
    assert cli.main(["draft-initial", *opts]) == 0
    assert api.create.call_count == 1
    msg = message_from_bytes(
        base64.urlsafe_b64decode(api.create.call_args.kwargs["body"]["message"]["raw"]),
        policy=policy.default,
    )
    assert "Erwachsene: 3" in msg.get_content()
    assert "1. Februar" in msg["Subject"]
    api.get.return_value.execute.return_value = {
        "message": message("draft", ["DRAFT"], To=hotel["email"], Subject=str(msg["Subject"]))
    }
    assert cli.main(["send-drafts", *opts]) == 0
    assert cli.main(init) == 0
    assert cli.main(["draft-initial", *opts]) == 0
    assert cli.main(["send-drafts", *opts]) == 0
    assert api.send.call_count == api.create.call_count == 1
    reply = message("r1", ["INBOX"], "Alpine EUR 250 per night\nOn Tuesday wrote:\nNot relevant")
    setup_thread(gmail, message("pending", ["DRAFT"]), reply)
    generate = model(monkeypatch, option)
    assert cli.main(["sync-replies", *opts]) == 0
    assert cli.main(["sync-replies", *opts]) == 0
    assert generate.call_count == 1
    prompt = json.loads(generate.call_args.kwargs["contents"])
    assert prompt["trip"]["guests"] == "3" and "Not relevant" not in prompt["hotel_reply"]
    with closing(store.connect(db)) as conn:
        assert len(store.load_rows(conn, "t1")) == 2
        assert conn.execute("select count(*) from messages").fetchone()[0] == 1
        assert conn.execute("select count(*) from offers").fetchone()[0] == 2
        row = store.load_rows(conn, "t1")[0]
        assert row["quote_amount"] == "1892.50"
        assert row["needs_review"] == "yes"
    assert cli.main(["dashboard", *opts, "--show-quotes", "--show-replies"]) == 0
    assert "Hotel Snow" in capsys.readouterr().out
    assert cli.main(["draft-clarifications", *opts]) == 0
    payload = api.create.call_args.kwargs["body"]["message"]
    assert payload["threadId"] == "thread1"
    rendered = message_from_bytes(base64.urlsafe_b64decode(payload["raw"]), policy=policy.default)
    assert "Schlafzimmer" in rendered.get_content()
    assert cli.main(["export", *opts, "--output", str(tmp_path / "export.csv")]) == 0
    assert cli.main(["draft-initial", *opts, "--guests", "9"]) == 1


def test_late_reply_prevents_followup(csv_args, gmail):
    path, opts = csv_args
    setup_thread(gmail)
    api = draft_result(gmail)
    assert cli.main(["draft-followups", *opts]) == 0
    assert api.create.call_count == 1
    assert store.read_csv(path)[0]["follow_up_status"] == "draft_created"
    api.get.return_value.execute.return_value = {
        "message": message("d", ["DRAFT"], To="info@snow.test")
    }
    setup_thread(gmail, message("answer", ["INBOX"], "Unfortunately fully booked"))
    assert cli.main(["send-followups", *opts]) == 1
    assert not api.send.called
    assert cli.main(["sync-replies", *opts, "--manual"]) == 0
    row = store.read_csv(path)[0]
    assert row["follow_up_status"] == "cancelled"
    assert row["quote_status"] == "declined"


def test_rejected_quote_and_retry(csv_args, gmail, monkeypatch, option):
    path, opts = csv_args
    reply = message("r1", ["INBOX"], "Leider haben wir keine Zimmer mehr frei.")
    setup_thread(gmail, reply)
    generate = model(monkeypatch, option)
    generate.side_effect = ValueError("broken schema")
    assert cli.main(["sync-replies", *opts]) == 1
    row = store.read_csv(path)[0]
    assert row["quote_status"] == "declined"
    assert row["failed_ids"] == "r1"
    generate.side_effect = None
    generate.return_value.text = json.dumps(
        {
            "quote_status": "declined",
            "offers": [],
            "summary": "No availability",
            "needs_follow_up": False,
        }
    )
    assert cli.main(["sync-replies", *opts]) == 0
    assert store.read_csv(path)[0]["failed_ids"] == ""


def test_fallback_requires_reference_or_user_confirmation(csv_args, gmail, monkeypatch, option):
    path, opts = csv_args
    ad = message("ad", ["INBOX"], "Newsletter", thread="other")
    setup_thread(gmail)
    messages = gmail.users().messages()
    messages.list.return_value.execute.return_value = {"messages": [{"id": "ad"}]}
    messages.get.side_effect = None
    messages.get.return_value.execute.return_value = ad
    generate = model(monkeypatch, option)
    assert cli.main(["sync-replies", *opts]) == 0
    assert not generate.called
    assert store.read_csv(path)[0]["ambiguous_replies"] == "ad"
    assert cli.main(["sync-replies", *opts, "--accept-reply-id", "ad"]) == 0
    assert generate.call_count == 1
    assert store.read_csv(path)[0]["matched_via"] == "sender_fallback"


def test_uncertain_send_is_blocked_then_recovered(csv_args, gmail, hotel):
    path, opts = csv_args
    store.write_csv(path, [hotel])
    api = draft_result(gmail)
    assert cli.main(["draft-initial", *opts]) == 0
    row = store.read_csv(path)[0]
    headers = {"Subject": row["draft_subject"], "Message-ID": row["draft_rfc"], "To": row["email"]}
    api.get.return_value.execute.return_value = {"message": message("d", ["DRAFT"], **headers)}
    api.send.return_value.execute.side_effect = RuntimeError("Interrupted")
    assert cli.main(["send-drafts", *opts]) == 1
    assert store.read_csv(path)[0]["draft_status"] == "sending"
    assert cli.main(["send-drafts", *opts]) == 0
    assert api.send.call_count == 1
    gmail.users().threads().get.return_value.execute.return_value = {
        "messages": [message("actual", ["SENT"], **headers)]
    }
    assert cli.main(["recover-sent", *opts]) == 0
    assert store.read_csv(path)[0]["gmail_message_id"] == "actual"


def test_changed_recipient_blocked(csv_args, gmail, hotel):
    path, opts = csv_args
    store.write_csv(path, [hotel])
    api = draft_result(gmail)
    assert cli.main(["draft-initial", *opts]) == 0
    api.get.return_value.execute.return_value = {
        "message": message("d", ["DRAFT"], To="elsewhere@other.test")
    }
    assert cli.main(["send-drafts", *opts]) == 1
    assert api.send.call_count == 0


def test_trip_boundaries_and_contact_reuse(tmp_path, config, hotel):
    path = tmp_path / "db.sqlite"
    store.register(path, "old", config, [hotel])
    store.register(path, "new", dict(config, guests="2"), [dict(hotel, email="")])
    with closing(store.connect(path)) as db:
        row = store.load_rows(db, "new")[0]
        assert row["email_status"] == "reused" and row["email"] == hotel["email"]
        assert not cli.has_initial(row)
    with pytest.raises(ValueError):
        store.register(path, "old", dict(config, guests="2"), [hotel])


def test_no_interactive_sign_in_without_token(tmp_path):
    with pytest.raises(ValueError, match="sign-in needed"):
        ORIGINAL_GMAIL(tmp_path / "client", tmp_path / "token", interactive=False)


def test_user_already_followed_up(csv_args, gmail):
    path, opts = csv_args
    setup_thread(gmail, message("later", ["SENT"], To="info@snow.test"))
    assert cli.main(["draft-followups", *opts]) == 1
    assert not gmail.users().drafts().create.called
    assert "follow_up_draft_id" not in store.read_csv(path)[0]


def test_two_identical_contacts_in_custom_column(tmp_path, config, hotel, gmail):
    api = draft_result(gmail)
    tracker = tmp_path / "list.csv"
    item = dict(hotel, alternate=hotel["email"], email="info@unrelated.test")
    store.write_csv(tracker, [item, dict(item, id="second")])
    opts = ["draft-initial", "--tracker", str(tracker), "--email-column", "alternate"]
    for k, v in config.items():
        opts.extend(["--" + k.replace("_", "-"), v])
    assert cli.main([*opts, "--limit", "1"]) == 0
    assert cli.main([*opts, "--only-missing"]) == 0
    assert api.create.call_count == 1
    assert store.read_csv(tracker)[0]["email"] == item["email"]


def test_replace_pending_clarification_for_latest_reply(csv_args, gmail, monkeypatch, option):
    path, opts = csv_args
    api = draft_result(gmail)
    model(monkeypatch, option)
    first = message("offer1", ["INBOX"], option["evidence"])
    setup_thread(gmail, first)
    assert cli.main(["sync-replies", *opts]) == 0
    assert cli.main(["draft-clarifications", *opts]) == 0
    assert store.read_csv(path)[0]["clarification_draft_id"] == "d1"

    second = message("offer2", ["INBOX"], option["evidence"])
    second["internalDate"] = str(STAMP + 120000)
    setup_thread(gmail, first, message("d1", ["DRAFT"]), second)
    assert cli.main(["sync-replies", *opts]) == 0
    assert cli.main(["send-clarifications", *opts]) == 0
    assert not api.send.called

    api.create.return_value.execute.return_value = {"id": "d2", "message": {"threadId": "thread1"}}
    assert cli.main(["draft-clarifications", *opts]) == 0
    assert api.create.call_count == 2
    latest = store.read_csv(path)[0]
    assert latest["clarification_parent_id"] == "offer2"
    assert latest["clarification_draft_id"] == "d2"
    assert json.loads(latest["previous_clarifications_json"])[0]["draft_id"] == "d1"
    assert cli.main(["sync-replies", *opts, "--message-id", "offer2"]) == 0
    assert cli.main(["draft-clarifications", *opts]) == 0
    assert api.create.call_count == 2
    api.get.return_value.execute.return_value = {
        "message": message("d2", ["DRAFT"], To="info@snow.test")
    }
    assert cli.main(["send-clarifications", *opts]) == 0
    api.send.assert_called_once_with(userId="me", body={"id": "d2"})
