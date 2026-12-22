import json
import sys
from unittest.mock import MagicMock

import pytest
import requests

import enrich_hotel_emails as enrich
import hotel_store as store
import hotel_web as web
import normalize_hotels as normalize
import scrape_hotels_google_places as scraper


def test_address_and_website_filters():
    assert not scraper.address_matches_town("Fisser Straße 1, 6532 Ladis, Austria", "Fiss, Austria")
    assert scraper.address_matches_town("Straße 1, 6533 Fiss, Österreich", "Fiss, Austria")
    assert not scraper.is_aggregator_website("https://hotel.test/offers")
    for host in ("despegar.com", "bluepillow.de", "de.booking.com"):
        assert scraper.is_aggregator_website("https://" + host)


def test_same_operator_distinct_hotels():
    a = dict(
        id="A",
        name="Alpen",
        formatted_address="1 A, Fiss",
        website_uri="https://group.test/a",
        website_source="places",
        national_phone_number="+43 123",
    )
    b = dict(
        a,
        id="B",
        name="Mountain",
        formatted_address="2 B, Fiss",
        website_uri="https://group.test/b",
    )
    twin = dict(a, id="C", name="Hotel Alpen")
    rows = normalize.normalize_rows([a, b, twin], "Fiss")
    assert len(rows) == 2
    assert rows[0]["merged_place_ids"] == "A,C"
    assert rows[0]["website_source"] == "places"


def test_retries_charge_google_budget(monkeypatch):
    retry = MagicMock(status_code=429)
    retry.raise_for_status.side_effect = requests.HTTPError("429")
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"places": [{"id": "A"}]}
    post = MagicMock(side_effect=[retry, ok])
    monkeypatch.setattr(scraper.requests, "post", post)
    monkeypatch.setattr(scraper.time, "sleep", lambda s: None)
    budget = scraper.RequestBudget(2)
    assert scraper.nearby_search("fake", 1, 1, 100, "hotel", budget=budget) == [{"id": "A"}]
    with pytest.raises(RuntimeError, match="limit"):
        scraper.nearby_search("fake", 1, 1, 100, "hotel", budget=budget)
    assert post.call_count == 2


def test_saturated_cell_resume_no_repeat(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "fake")
    monkeypatch.setattr(scraper, "geocode_town", lambda *_: scraper.Bounds(47, 10, 47, 10))
    place = {"id": "p", "displayName": {"text": "Hotel"}, "formattedAddress": "One, 6533 Fiss"}
    full = MagicMock(status_code=200)
    full.json.return_value = {"places": [place] * 20}
    empty = MagicMock(status_code=200)
    empty.json.return_value = {}
    post = MagicMock(side_effect=[full] + [empty] * 5)
    monkeypatch.setattr(scraper.requests, "post", post)
    get = MagicMock()
    get.return_value.status_code = 200
    get.return_value.json.return_value = dict(place, websiteUri="https://snow.test")
    monkeypatch.setattr(scraper.requests, "get", get)
    path = tmp_path / "raw.csv"
    opts = [
        "scraper",
        "--town",
        "Fiss",
        "--csv",
        str(path),
        "--max-depth",
        "1",
        "--sleep",
        "0",
        "--details-sleep",
        "0",
    ]
    monkeypatch.setattr(sys, "argv", [*opts, "--max-calls", "2"])
    with pytest.raises(SystemExit):
        scraper.main()
    assert post.call_count == 2 and not path.exists()
    monkeypatch.setattr(sys, "argv", [*opts, "--resume", "--max-calls", "5"])
    assert scraper.main() == 0
    assert post.call_count == 6 and get.call_count == 1
    assert store.read_csv(path)[0]["website_source"] == "places"


def test_directory_and_enrichment(tmp_path, monkeypatch):
    entry = {
        "@type": "Hotel",
        "name": "Snow",
        "url": "https://snow.test",
        "address": {"addressLocality": "Fiss", "streetAddress": "Main 1"},
    }
    html = (
        '<script type="application/ld+json">'
        + json.dumps({"itemListElement": [{"item": entry}]})
        + "</script>"
    )
    monkeypatch.setattr(web, "download", lambda url: (html.encode(), "text/html", url))
    raw, normalized, prospects = [
        str(tmp_path / f"{name}.csv") for name in ("raw", "normalized", "prospects")
    ]
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "scraper",
            "--town",
            "Fiss",
            "--csv",
            raw,
            "--no-places",
            "--directory",
            "https://tourism.test/hotels",
        ],
    )
    assert scraper.main() == 0
    monkeypatch.setattr(sys, "argv", ["normalize", "--input", raw, "--output", normalized])
    assert normalize.main() == 0
    monkeypatch.setattr(
        enrich,
        "download",
        lambda url: (b'<a href="mailto:info@snow.test">Email</a>', "text/html", url),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "enrich",
            "--input",
            normalized,
            "--output",
            prospects,
            "--max-pages",
            "1",
            "--sleep",
            "0",
        ],
    )
    assert enrich.main() == 0
    row = store.read_csv(prospects)[0]
    assert row["canonical_name"] == "Snow" and row["email_confidence"] == "medium"
    assert row["email_source"] == "https://snow.test"
    assert not store.eligible(row)
    row["email_confidence"] = "verified"
    assert store.eligible(row)


def test_confidence_and_contact_links(monkeypatch, hotel):
    def fetch(url):
        html = '<a href="/kontakt">Kontakt</a><p>Web design by sales@agency.test</p>'
        if "kontakt" in url:
            html = "<p>info [at] snow [dot] test</p>"
        return html.encode(), "text/html", url

    monkeypatch.setattr(enrich, "download", fetch)
    assert enrich.contact_for(hotel, 1)["email_candidate"] == "sales@agency.test"
    contact = enrich.contact_for(hotel, 2, 0)
    assert contact["email"] == "info@snow.test" and contact["email_confidence"] == "high"
    assert contact["email_source"].endswith("/kontakt")


def test_web_limits(monkeypatch):
    for url in (
        "https://127.0.0.1",
        "https://[::1]",
        "http://192.168.3.1",
        "file:///tmp/file",
        "https://x:y@a.test",
    ):
        with pytest.raises(ValueError):
            web.public_url(url)
    with pytest.raises(ValueError):
        web.public_url("http://nonsecure.test", https=True)


def test_one_command_preparation_and_resume(tmp_path, monkeypatch, config):
    from contextlib import closing

    import prepare_trip

    raw = tmp_path / "regional.csv"
    store.write_csv(
        raw,
        [
            {
                "name": "Snow",
                "formatted_address": "1 Main, Fiss",
                "website_uri": "https://snow.test",
            },
            {
                "name": "North",
                "formatted_address": "3 King, Ladis",
                "website_uri": "https://north.test",
            },
        ],
    )
    config.update(destinations=["Fiss", "Ladis"], seeds={"Fiss": [str(raw)], "Ladis": [str(raw)]})
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(config))
    db = tmp_path / "demo.sqlite"
    opts = [
        "--config",
        str(plan),
        "--work-dir",
        str(tmp_path),
        "--db",
        str(db),
        "--trip",
        "winter",
        "--no-places",
    ]
    contacts = MagicMock(return_value={"email_status": "review", "email_confidence": "medium"})
    monkeypatch.setattr(enrich, "contact_for", contacts)
    monkeypatch.setattr(enrich.time, "sleep", lambda s: None)
    assert prepare_trip.main(opts) == 0
    assert prepare_trip.main(opts + ["--resume"]) == 0
    assert contacts.call_count == 2
    with closing(store.connect(db)) as conn:
        assert len(store.load_rows(conn, "winter")) == 2
