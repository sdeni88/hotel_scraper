from unittest.mock import MagicMock

import pytest
import requests

import hotel_email_pipeline as cli


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network or OAuth call")

    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "get_gmail_service", forbidden)
    monkeypatch.setattr(cli.genai, "Client", forbidden)
    monkeypatch.setattr(requests.Session, "request", forbidden)
    for name in ("GEMINI_API_KEY", "GOOGLE_MAPS_API_KEY", "HOTEL_DB"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def config():
    return dict(
        town="Fiss",
        checkin="2031-02-01",
        checkout="2031-02-08",
        guests="3",
        children="0",
        sender_name="Example Guest",
    )


@pytest.fixture
def hotel():
    return dict(
        id="placeA",
        canonical_name="Hotel Snow",
        email="info@snow.test",
        website_uri="https://snow.test",
        email_confidence="verified",
        email_source="https://snow.test/contact",
        website_source="places",
        latitude="47.06",
        longitude="10.62",
        rating="4.3",
    )


@pytest.fixture
def gmail(monkeypatch):
    service = MagicMock()
    monkeypatch.setattr(cli, "get_gmail_service", lambda *_: service)
    service.users().messages().list().execute.return_value = {}
    return service


@pytest.fixture
def option():
    return dict(
        room_type="Alpine",
        amount="250",
        currency="EUR",
        occupancy="3",
        basis="night",
        fees="itemized",
        cleaning="90",
        tourist_tax="52.50",
        other_fees="0",
        fits_request="yes",
        breakfast_included="yes",
        kitchenette="yes",
        separate_bedroom="unknown",
        parking="no",
        ev_charging="unknown",
        deposit="25%",
        cancellation_policy="Flexible",
        evidence="Alpine EUR 250 per night",
    )
