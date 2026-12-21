import base64
import io
import json
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

import dashboard
import hotel_offers as offers
import hotel_store as store


def test_prices(config, option):
    def price(**changes):
        return offers.normalize_offer(
            offers.Offer(**dict(option, **changes)), config, option["evidence"]
        )["stay_total"]

    assert price() == "1892.50"
    assert price(basis="stay", fees="included") == "250.00"
    assert not price(tourist_tax="")
    assert not price(other_fees="-100")
    assert not price(fits_request="unknown")
    assert not price(currency="€")
    assert not price(evidence="not in the reply")
    assert not price(basis="unknown")


def test_pdf_and_link_imports(monkeypatch):
    reader = MagicMock()
    reader.is_encrypted = False
    page = MagicMock()
    page.extract_text.return_value = "Sample offer"
    reader.pages = [page]
    monkeypatch.setattr(offers, "PdfReader", lambda _: reader)
    msg = {
        "id": "r",
        "payload": {
            "parts": [
                {
                    "mimeType": "application/pdf",
                    "body": {"data": base64.urlsafe_b64encode(b"pdf").decode()},
                }
            ]
        },
    }
    assert offers.attachments(None, msg) == (["Sample offer"], [])
    reader.is_encrypted = True
    assert offers.attachments(None, msg)[1]
    monkeypatch.setattr(
        offers, "download", lambda *a, **kw: (b"<p>Offer</p>", "text/html", "https://snow.test")
    )
    assert offers.linked_text("https://snow.test") == "Offer"


def test_spreadsheet_and_dashboard(tmp_path, monkeypatch, config, hotel, option):
    db = tmp_path / "db.sqlite"
    store.register(db, "demo", config, [hotel])
    offer = offers.normalize_offer(offers.Offer(**option), config, option["evidence"])
    with closing(store.connect(db, True)) as conn, conn:
        row = store.load_rows(conn, "demo")[0]
        row.update(
            offers_json=json.dumps([offer]),
            last_reply_id="r",
            sent_status="sent",
            response_status="reply_received",
            canonical_name="=1+1",
        )
        conn.execute("UPDATE enquiries SET snapshot=?", (json.dumps(row),))
    records = dashboard.compare([row], (47.06, 10.62))
    assert records[0]["Distance (m)"] == 0 and records[0]["Stay total"] == 1892.5
    book = load_workbook(io.BytesIO(dashboard.workbook({"Rooms": records})))
    assert book.active["A2"].data_type == "s"
    monkeypatch.setenv("HOTEL_DB", str(db))
    screen = AppTest.from_file(str(Path(dashboard.__file__)), default_timeout=15).run()
    assert not screen.exception
    assert screen.metric[3].value == "1"
    assert "1892" in str(screen.dataframe[0].value["Stay total"][0])
    screen.multiselect[0].set_value(["Parking"]).run()
    assert screen.dataframe[0].value.empty and not screen.exception
