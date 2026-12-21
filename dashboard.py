"""Read-only, local Streamlit companion for the hotel sourcing CLI."""

from __future__ import annotations

import io
import json
import math
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import streamlit as st
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill

from hotel_store import connect, eligible, load_rows, load_settings

AMENITIES = {
    "Breakfast": "breakfast_included",
    "Kitchenette": "kitchenette",
    "Separate bedroom": "separate_bedroom",
    "Parking": "parking",
    "EV charging": "ev_charging",
}


def number(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (ValueError, TypeError):
        return None


def distance(row, point):
    if not point:
        return None
    la, lo = number(row.get("latitude")), number(row.get("longitude"))
    if la is None or lo is None:
        return None
    a, b, x, y = map(math.radians, [la, lo, *point])
    v = math.sin((a - x) / 2) ** 2 + math.cos(a) * math.cos(x) * math.sin((b - y) / 2) ** 2
    return round(12742000 * math.asin(math.sqrt(max(0, min(1, v)))))


def name(row):
    return row.get("canonical_name") or row.get("name") or row["property_id"]


def gmail(mid):
    return "https://mail.google.com/mail/u/0/#all/" + quote(mid, safe="") if mid else ""


def compare(rows, point=None):
    results = []
    for row in rows:
        for option in json.loads(row.get("offers_json") or "[]"):
            results.append(
                {
                    "Property": name(row),
                    "Room": option["room_type"],
                    "Stay total": number(option["stay_total"]),
                    "Currency": option["currency"],
                    "Rating": number(row.get("rating")),
                    "Distance (m)": distance(row, point),
                    **{k: option[v] for k, v in AMENITIES.items()},
                    "Cancellation": option["cancellation_policy"],
                    "Deposit": option["deposit"],
                    "Check": option["review_reason"],
                    "Gmail": gmail(row.get("last_reply_id")),
                    "Quoted amount": option["amount"],
                    "Basis": option["basis"],
                    "Occupancy": option["occupancy"],
                    "Fees": option["fees"],
                    "Cleaning": option["cleaning"],
                    "Tax": option["tourist_tax"],
                    "Other fees": option["other_fees"],
                    "Evidence": option["evidence"],
                    "ID": row["property_id"],
                }
            )
    return results


def workbook(sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, records in sheets.items():
        sheet = wb.create_sheet(title)
        if not records:
            sheet.append(["No entries"])
            continue
        keys = list(records[0])
        sheet.append(keys)
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="19463D")
            sheet.column_dimensions[cell.column_letter].width = 24
        sheet.freeze_panes = "B2"
        for record in records:
            row = sheet.max_row + 1
            for i, key in enumerate(keys, 1):
                value = record.get(key)
                cell = sheet.cell(row=row, column=i)
                if isinstance(value, str):
                    cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
                    cell.data_type = "s"
                else:
                    cell.value = value
        sheet.auto_filter.ref = sheet.dimensions
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def source_data(path):
    with closing(connect(path)) as db:
        trips = [x[0] for x in db.execute("SELECT trip FROM trips ORDER BY rowid DESC")]
        if not trips:
            st.info("Import a trip to start.")
            st.stop()
        trip = st.sidebar.selectbox("Trip", trips)
        db.execute("BEGIN")
        config = load_settings(db, trip)
        rows = load_rows(db, trip)
        history = []
        for hotel, raw in db.execute(
            "SELECT hotel,details FROM messages WHERE trip=? ORDER BY received DESC", (trip,)
        ):
            message = json.loads(raw)
            history.append(
                {
                    "ID": hotel,
                    "Received": message["received"],
                    "From": message["sender"],
                    "Subject": message["subject"],
                    "Summary": message["summary"],
                    "Gmail": gmail(message["id"]),
                    "Check": message["interpretation_error"],
                    "Options": json.dumps(message["offers"], ensure_ascii=False),
                }
            )
    return trip, config, rows, history


def main():
    st.set_page_config(page_title="Hotel desk", page_icon="🏔️", layout="wide")
    st.sidebar.title("Hotel desk")
    path = Path(os.environ.get("HOTEL_DB", "data/hotels.sqlite"))
    if not path.is_file():
        st.title("Your first trip")
        st.info(
            "Create a trip with init-trip. Set HOTEL_DB if your database is outside data/hotels.sqlite."
        )
        return
    try:
        _trip, config, rows, history = source_data(path)
    except sqlite3.Error:
        st.error("Could not read the hotel database. Check HOTEL_DB and run init-trip first.")
        return
    st.sidebar.button("Refresh from database")
    st.sidebar.divider()
    st.sidebar.subheader("Compare options")
    point = None
    if st.sidebar.checkbox("Measure from a landmark"):
        la = st.sidebar.number_input("Latitude", -90.0, 90.0, format="%.6f")
        lo = st.sidebar.number_input("Longitude", -180.0, 180.0, format="%.6f")
        point = (la, lo)
        st.sidebar.caption("Straight-line distance. Walking routes may be longer.")
    options = compare(rows, point)
    nights = (date.fromisoformat(config["checkout"]) - date.fromisoformat(config["checkin"])).days
    st.markdown(":green[**ACCOMMODATION SEARCH**]")
    st.title(config["town"])
    st.caption(
        f"{date.fromisoformat(config['checkin']):%d %b %Y}  →  {date.fromisoformat(config['checkout']):%d %b %Y}   ·   {nights} nights   ·   "
        f"{config['guests']} adults   ·   Children {config['children']}"
    )
    properties = []
    for row in rows:
        note = (
            row.get("interpretation_error")
            or row.get("ambiguous_replies")
            or (
                "Check contact"
                if not eligible(row)
                else "Review offer"
                if row.get("needs_review") == "yes"
                else ""
            )
        )
        properties.append(
            {
                "Property": name(row),
                "Email": row.get("email") or row.get("email_candidate", ""),
                "Contact": row.get("email_confidence", ""),
                "Status": row.get("quote_status") or row.get("draft_status", ""),
                "Check": note,
                "Address": row.get("formatted_address", ""),
                "Source": row.get("email_source", ""),
                "Form": row.get("contact_form", ""),
                "Gmail": gmail(row.get("gmail_thread_id", "")),
                "ID": row["property_id"],
            }
        )
    for col, (label, count) in zip(
        st.columns(5),
        [
            ("Properties", len(rows)),
            ("Contacted", sum(r.get("sent_status") == "sent" for r in rows)),
            ("Replied", sum(r.get("response_status") == "reply_received" for r in rows)),
            ("Room options", len(options)),
            ("Check manually", sum(bool(p["Check"]) for p in properties)),
        ],
    ):
        col.metric(label, count, border=True)
    links = {"Gmail": st.column_config.LinkColumn("Gmail", display_text="Open reply")}
    compare_tab, properties_tab, mail_tab = st.tabs(
        ["Compare stays", "Properties & map", "Reply history"]
    )
    with compare_tab:
        if not options:
            st.info(
                "Sync replies to compare room options. Check unmatched messages under Properties & map."
            )
        else:
            c1, c2, c3 = st.columns([1, 1, 2])
            currencies = sorted({r["Currency"] for r in options if r["Currency"]})
            currency = c1.selectbox("Currency", currencies or ["Unknown"])
            budget = c2.number_input("Maximum stay total (0 for any)", min_value=0, value=0)
            required = c3.multiselect("Required amenities", list(AMENITIES))
            minimum = st.sidebar.slider("Minimum rating", 0.0, 5.0, 0.0, 0.1)
            cancellation = st.sidebar.text_input("Cancellation terms contain")
            maximum = (
                st.sidebar.number_input("Maximum metres (0 for any)", min_value=0) if point else 0
            )
            certain = st.sidebar.checkbox("Only show calculated totals", value=False)
            selected = [
                o
                for o in options
                if (o["Currency"] or "Unknown") in {currency, "Unknown"}
                and (not budget or o["Stay total"] is not None and o["Stay total"] <= budget)
                and (not certain or o["Stay total"] is not None)
                and (o["Rating"] or 0) >= minimum
                and all(o[key] == "yes" for key in required)
                and cancellation.casefold() in o["Cancellation"].casefold()
                and (
                    not point
                    or not maximum
                    or o["Distance (m)"] is not None
                    and o["Distance (m)"] <= maximum
                )
            ]
            selected.sort(
                key=lambda o: (o["Stay total"] is None, o["Stay total"] or 0, -(o["Rating"] or 0))
            )
            st.caption(
                f"{len(selected)} matching options · lowest comparable stay total first. "
                "Blank totals need review. Check original quotes before booking."
            )
            visible_fields = ["Property", "Room", "Stay total", "Currency", "Rating"]
            if point:
                visible_fields.append("Distance (m)")
            visible_fields.extend(["Breakfast", "Kitchenette", "Check", "Gmail"])
            st.dataframe(
                selected,
                hide_index=True,
                column_order=visible_fields,
                column_config={**links, "Stay total": st.column_config.NumberColumn(format="%.2f")},
                width="stretch",
            )
            if selected:
                index = st.selectbox(
                    "Inspect a quote",
                    range(len(selected)),
                    format_func=lambda i: (
                        f"{i + 1}. {selected[i]['Property']} · {selected[i]['Room']}"
                    ),
                )
                item = selected[index]
                with st.container(border=True):
                    left, right = st.columns([3, 1])
                    left.text(item["Evidence"])
                    if item["Gmail"]:
                        right.link_button("Open source in Gmail", item["Gmail"])
                    st.caption("Cancellation and deposit")
                    st.text(
                        (item["Cancellation"] or "Unknown")
                        + "  ·  "
                        + (item["Deposit"] or "Unknown")
                    )
                    with st.expander("Price details and amenities"):
                        st.table(
                            [
                                {
                                    k: v
                                    for k, v in item.items()
                                    if k
                                    in [
                                        "Basis",
                                        "Quoted amount",
                                        "Occupancy",
                                        "Cleaning",
                                        "Tax",
                                        "Other fees",
                                    ]
                                }
                            ]
                        )
                        st.table([{k: item[k] for k in AMENITIES}])
    with properties_tab:
        review = st.checkbox("Only show items to check")
        visible = [p for p in properties if not review or p["Check"]]
        st.dataframe(visible, hide_index=True, column_config=links, width="stretch")
        if st.checkbox("Show map (loads external map tiles)"):
            ids = {p["ID"] for p in visible}
            coords = [
                {"lat": number(r.get("latitude")), "lon": number(r.get("longitude"))}
                for r in rows
                if r["property_id"] in ids
            ]
            frame = pd.DataFrame(coords).dropna()
            if frame.empty:
                st.info("No coordinates available.")
            else:
                st.map(frame)
    with mail_tab:
        st.dataframe(history, hide_index=True, column_config=links, width="stretch")
    st.sidebar.divider()
    st.sidebar.download_button(
        "Export all to Excel",
        workbook({"Rooms": options, "Properties": properties, "Replies": history}),
        file_name="hotel-offers.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    st.sidebar.caption("Read only. Manage enquiries through the command line.")


if __name__ == "__main__":
    main()
