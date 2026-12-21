# Hotel desk

Find hotels in one or more towns, check their contact details, draft family accommodation enquiries in German or English, and compare actual replies. The command line controls Gmail. The local Streamlit dashboard is read-only. No command books a room.

## Set up

Use Python 3.12. Run the following in the repository root.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
mkdir -p data
cp .env.example .env
cp trip.example.json data/trip.json
```

Edit the example dates, destination, adult count, children and ages, preferences and signature before using it. `town` is printed in the enquiry. `destinations` contains the exact towns to search. Set `language` to `de` or `en` and write free text in that language. Optional `from_email` must be a sender address on the Gmail account.

Supply credentials only for the features you use.

- Google Geocoding and Places use `GOOGLE_MAPS_API_KEY` from the environment or local `.env`. These calls can incur charges.
- Gmail requires a desktop OAuth client in `credentials.json`. The first interactive Gmail action opens a sign-in flow and writes `token.json`. Check the account before granting compose and modify access.
- Reply analysis uses `GEMINI_API_KEY`. Set `GEMINI_MODEL` to a structured-output model available to your account. The example uses a preview model. Choose `--manual` to record replies without sending their content to Gemini.

Store credentials, trip plans, trackers, downloaded text, logs and databases privately. Use `data/` for local work. Back up the database between trips. The database and exports contain email addresses and booking terms in plain text.

## Prepare a trip

```bash
python prepare_trip.py --config data/trip.json --trip winter --max-calls 250 --max-searches 20
streamlit run dashboard.py
```

This searches for hotels and lodging, normalizes property records, checks up to six pages per website and imports the results into `data/hotels.sqlite`. It never opens Gmail. Start Streamlit from the repository root so the loopback-only configuration applies. Open the local address it prints. Set `HOTEL_DB` in your shell to view another database.

A search cell with 20 results triggers smaller overlapping searches. Default radius is 800 metres with 45% overlap. Subdivision stops after two levels or at a 150-metre radius. Remaining saturated cells signal possible gaps. The locality filter uses a comma-separated address component and supports a leading numeric postcode. Inspect results when local spellings or postal formats differ.

`--max-calls` counts Google requests including retries **per town per invocation**. `--max-searches` limits fallback website lookups per town, each with up to three DDGS queries. Directory and website visits are separate. A budget stop preserves completed Google responses in a local checkpoint. To continue with a new request allowance, repeat the same command with `--resume`. Reuse the same configuration. Completed contact rows are skipped and failed fetches can retry. Use a new trip ID for a different stay.

### Regional sources

For multi-town or directory searches, add keys like these to the trip JSON. Substitute real public directory URLs or local files you are authorized to use.

```json
{
  "destinations": ["Fiss, Austria", "Ladis, Austria"],
  "directories": {"Fiss, Austria": ["https://tourism.example/lodging"]},
  "seeds": {"Ladis, Austria": ["data/ladis-list.csv"]}
}
```

Each directory URL reads one static page containing schema.org lodging records in JSON-LD. Supply additional pages explicitly. JavaScript-only and login-only listings need a CSV. Seed columns are `name`, `formatted_address` and optionally `website_uri`, `id` and `source_url`. Use `--no-places` to skip Google and `--max-searches 0` to disable DDGS. Enrichment still visits public hotel websites. No universal coverage is implied.

### Verify recipients

Review the dashboard and the numbered `data/winter/*-contacts.csv` files. Shared domains and phone numbers alone do not merge properties. Only one initial enquiry is prepared per email address per trip. A shared operator's replies appear on the contacted property.

- High confidence requires a recognized general or reservations mailbox on the domain supplied by Places. This is a heuristic.
- Review medium and low confidence contacts, search results and directory sites. Check the source link and any contact form. Copy a confirmed candidate into `email` and set `email_confidence` to `verified`. Set `excluded` to `yes` to skip a property.
- A manually verified address can be reused on a future trip when the property ID and domain match. For hand-maintained input with no crawler metadata, a valid address is treated as supplied by the operator.

After edits, reimport each fresh list. Use additional `--input` flags for other towns. Existing correspondence stays intact. A row with a draft or send attempt is protected from reimport, so verify recipients **before** drafting.

```bash
python hotel_email_pipeline.py init-trip --db data/hotels.sqlite --trip winter \
  --config data/trip.json --input data/winter/1-contacts.csv
```

## Enquiries

These examples use a Bash array to select the same trip each time.

```bash
trip=(--db data/hotels.sqlite --trip winter)
python hotel_email_pipeline.py draft-initial "${trip[@]}" --dry-run --limit 3
python hotel_email_pipeline.py draft-initial "${trip[@]}" --limit 3
python hotel_email_pipeline.py send-drafts "${trip[@]}" --dry-run
```

The first command previews text locally. The second **creates Gmail drafts**. The third lists pending sends without signing in. Inspect drafts in Gmail. Templates can be overridden with `--template-file`. Only the explicit send commands below deliver email. Without `--limit`, they process every eligible draft of that type. Keep a single authoritative tracker per trip.

```bash
# Sends one actual enquiry
python hotel_email_pipeline.py send-drafts "${trip[@]}" --limit 1
```

The tracker records pending work before Gmail mutations. A timeout leaves the operation pending instead of automatically attempting it again. Run `recover-sent` after a manual send or interruption. It checks the stored Gmail thread and message identifiers. If Gmail changed the identifier or evidence is incomplete, inspect Gmail and the tracker manually. Do not start a second tracker to retry.

## Responses and follow-ups

```bash
python hotel_email_pipeline.py sync-replies "${trip[@]}" --manual
python hotel_email_pipeline.py dashboard "${trip[@]}" --show-quotes --show-due --show-replies
python hotel_email_pipeline.py export "${trip[@]}" --output data/winter-snapshot.csv
```

Use `sync-replies` without `--manual` for Gemini. It submits matched reply text and trip details for structured interpretation. The dashboard compares the latest response per property, with previous messages and alternatives in Reply history. Excel includes all rooms, properties and replies. Use the Excel export for spreadsheet viewing. Raw CSV preserves source text and is intended for data exchange.

- Sender matches in a new thread need a reference to the original message or your confirmation. Review the reported Gmail ID and use `--accept-reply-id ID` or `--ignore-reply-id ID` on sync. Unconfirmed matches pause follow-ups.
- Use `--message-id ID` to reprocess a matched reply, including one previously handled manually. Model failures are flagged and retry on subsequent model sync. The fallback can recognize clear rejections but never creates a priced offer.
- Add `--pdf` to include readable PDF text. At most three PDFs, 5 MiB and 20 pages each. Encrypted, scanned or oversized files require manual review. For a selected public quotation, use `--message-id ID --quote-url 'https://…'`. The CLI only follows links you supply. Verify that the link belongs to the reply. No OCR, session cookies or booking actions.
- Python calculates whole-stay totals for matching dates and occupancy with a known currency, price basis and mandatory fees. Deposits are separate. Verify all amounts against the source email, especially taxes and attachments. Map distances are straight-line estimates.

Follow-ups become eligible after four days by default. Change the interval with `--followup-after-days`. Clarification drafts ask about missing stay terms. Review replies before sending either type. New replies block stale follow-ups. A cancelled draft may still be visible in Gmail and should be discarded there.

```bash
python hotel_email_pipeline.py draft-followups "${trip[@]}" --dry-run
python hotel_email_pipeline.py draft-clarifications "${trip[@]}" --dry-run
```

Remove `--dry-run` to create the drafts. After inspection use `send-followups` or `send-clarifications`, each with the same trip arguments and optional `--limit`.

### Optional scheduled sync

After interactive authorization, use a local scheduler. This sample cron entry runs a model sync every six hours and does not create drafts or send email. Replace the directory and trip name. No schedule is installed by the application.

```cron
15 */6 * * * cd /path/to/hotel_scraper && .venv/bin/python hotel_email_pipeline.py sync-replies --db data/hotels.sqlite --trip winter --non-interactive >> data/sync.log 2>&1
```

## Standalone stages and existing CSV trackers

```bash
python scrape_hotels_google_places.py --town 'Fiss, Austria' --region AT --language de --csv data/raw.csv
python normalize_hotels.py --input data/raw.csv --output data/normalized.csv --town Fiss
python enrich_hotel_emails.py --input data/normalized.csv --output data/enriched.csv
cp data/enriched.csv data/tracker.csv
python hotel_email_pipeline.py draft-initial --tracker data/tracker.csv \
  --town Fiss --checkin 2031-02-01 --checkout 2031-02-08 \
  --guests 2 --children '1 (6 Jahre)' --sender-name 'Example Guest' --dry-run
```

Keep using `--tracker data/tracker.csv` for that enquiry. CSV mode saves trip settings on the first write and retains the latest interpretation. Use the same travel arguments for legacy trackers missing settings. Existing scraped addresses without confidence metadata need verification before further outreach. Do not import an active tracker as a new trip or overwrite it with discovery results.

## Offline verification

```bash
python -m pip install pytest
python -m pytest -q
```

The tests use temporary inputs and simulated service responses. They do not require credentials, paid API calls or a real Gmail account.
