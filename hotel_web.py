"""Small, bounded public-page fetcher shared by discovery and quote imports."""

from __future__ import annotations

import ipaddress
import json
import socket
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup


def public_url(url, *, https=False):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ({"https"} if https else {"http", "https"})
        or parsed.username is not None
        or not parsed.hostname
        or parsed.port not in (None, 80, 443)
        or "\\" in url
    ):
        raise ValueError("Expected a public website")
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    for result in addresses:
        ip = ipaddress.ip_address(result[4][0])
        if not ip.is_global or ip.is_multicast:
            raise ValueError("Non-public address")
    if not addresses:
        raise ValueError("No address found")


def download(url, *, pdf=False, timeout=15):
    """Check each redirect before following it. Never send local credentials."""
    with requests.Session() as session:
        session.trust_env = False
        for _ in range(5):
            public_url(url, https=pdf)
            with session.get(url, timeout=timeout, allow_redirects=False, stream=True) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
                    continue
                response.raise_for_status()
                mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if mime not in {"text/html", "application/xhtml+xml"} and not (
                    pdf and mime == "application/pdf"
                ):
                    raise ValueError("Expected an HTML page or supported PDF")
                buf = bytearray()
                for part in response.iter_content(64 * 1024):
                    buf.extend(part)
                    if len(buf) > (5 if pdf else 2) * 1024**2:
                        raise ValueError("Response too large")
                return bytes(buf), mime, url
    raise ValueError("Too many redirects")


def directory_rows(url):
    """Read schema.org properties in a regional tourism directory, including ItemList."""
    raw, _, final = download(url)
    soup = BeautifulSoup(raw, "lxml")

    def walk(item):
        if isinstance(item, list):
            for entry in item:
                yield from walk(entry)
        elif isinstance(item, dict):
            types = item.get("@type", [])
            if isinstance(types, str):
                types = [types]
            if isinstance(types, list) and any(
                t in types
                for t in (
                    "Hotel",
                    "LodgingBusiness",
                    "Apartment",
                    "BedAndBreakfast",
                    "Hostel",
                    "Resort",
                    "VacationRental",
                )
            ):
                address = item.get("address", {})
                if isinstance(address, dict):
                    address = ", ".join(
                        str(address[k])
                        for k in (
                            "streetAddress",
                            "postalCode",
                            "addressLocality",
                            "addressCountry",
                        )
                        if address.get(k)
                    )
                site = item.get("url") or ""
                if isinstance(site, dict):
                    site = site.get("@id", "")
                if not isinstance(site, str) or urlsplit(site).hostname == urlsplit(final).hostname:
                    site = ""
                if item.get("name") and isinstance(address, str) and address:
                    yield {
                        "name": str(item["name"]),
                        "formatted_address": address,
                        "website_uri": site if site.startswith(("https://", "http://")) else "",
                        "source_url": final,
                        "website_source": "directory",
                        "national_phone_number": str(item.get("telephone") or ""),
                    }
            for child in item.values():
                yield from walk(child)

    for node in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.get_text())
        except ValueError:
            continue
        yield from walk(data)
