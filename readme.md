# 🏨 Hotel Outreach Pipeline

An end-to-end Python toolkit to:

- Discover hotels via Google Places API
- Enrich listings with real (non-aggregator) websites
- Extract contact details
- Send outreach emails via Gmail
- Track replies and availability
- Interpret responses using Gemini (LLM)
- Manage follow-ups automatically

Designed for practical use cases like checking availability across dozens of hotels quickly and systematically.

---

## 🚀 Overview

This project automates the full workflow:

1. **Discover hotels** in a location
2. **Clean and enrich data** (remove aggregators, find real websites)
3. **Send outreach emails**
4. **Track replies** (even if not in the same thread)
5. **Extract structured offers** (price, availability, etc.)
6. **Follow up automatically**

---

## ✨ Key Features

### 🏨 Hotel Discovery
- Google Places API (Nearby Search + Details)
- Grid-based search for full coverage
- Deduplication across overlapping search areas

### 🌐 Website Enrichment
- Detect and ignore aggregator sites (Booking, Expedia, etc.)
- Automatically find official hotel websites via search fallback
- Score and select best candidate domain

### 📧 Email Automation
- Draft Gmail emails programmatically
- Batch sending
- Avoid duplicate outreach
- Track Gmail thread + message IDs

### 📬 Reply Tracking
- Sync replies from Gmail
- Works even if hotels reply as new emails
- Extract full email body (not just snippet)

### 🧠 AI Interpretation (Gemini)
Extract and normalize into structured CSV:
- Availability
- Price
- Room type
- Breakfast inclusion
- Cancellation policy

### 🔁 Follow-ups
- Auto-draft follow-ups after X days
- Send only when needed

### 📊 Dashboard
Track at a glance:
- Sent emails
- Replies
- Offers
- Follow-ups

---

## 📁 Project Structure

```
hotel-scraper/
├── scrape_hotels_google_places.py       # Hotel discovery + enrichment
├── hotel_email_pipeline.py              # Email + tracking pipeline
├── backfill_full_reply_bodies_gemini.py # Reprocess replies with LLM
├── hotel_email_template_de.txt          # Email template
├── requirements.txt
├── .gitignore
├── env.example
└── data/                                # Local outputs (ignored by git)
```

---

## ⚙️ Setup

### 1. Clone the repository

```bash
git clone https://github.com/YOUR_USERNAME/hotel-scraper.git
cd hotel-scraper
```

### 2. Create virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 🔑 Environment Variables

Create a `.env` file (not committed):

```
GEMINI_API_KEY=your_key
GOOGLE_MAPS_API_KEY=your_key
```

Or export manually:

```bash
export GEMINI_API_KEY="your_key"
export GOOGLE_MAPS_API_KEY="your_key"
```

### Gmail Setup

You need:
- `credentials.json` (OAuth client)
- `token.json` (auto-generated on first run)

These files are never committed.

---

## 🏨 Step 1 — Discover Hotels

```bash
python3 scrape_hotels_google_places.py \
  --town "Fiss, Austria" \
  --csv data/fiss_hotels.csv \
  --radius 800 \
  --overlap 0.45 \
  --region AT \
  --language de \
  --verbose
```

### 📐 Radius and Overlap

The scraper uses a grid of overlapping circles to ensure full coverage.

**`--radius`** — Search radius in meters per API call.

- Smaller radius → better coverage, more API calls
- Larger radius → fewer calls, more risk of missing results

**`--overlap`** — Overlap between adjacent circles.

- Higher overlap → better coverage
- Lower overlap → faster, less complete

**Recommended settings:**

| Scenario | Settings |
|---|---|
| Balanced | `--radius 800 --overlap 0.45` |
| Maximum coverage | `--radius 600 --overlap 0.50` |
| Fast / low cost | `--radius 1200 --overlap 0.30` |

## Step 2 - Normalize the list

Deduplication:

```bash
python3 normalize_hotels.py \
  --input data/fiss_hotels.csv \
  --output data/fiss_hotels_normalized.csv \
  --town "Fiss"
```

---

## 📮 Step 3 — Enrich Emails

Use the normalized hotel list and try to extract direct contact email addresses from official hotel websites.

```bash
python3 enrich_hotel_emails.py \
  --input data/fiss_hotels_normalized.csv \
  --output data/fiss_hotels_enriched.csv \
  --email-column email \
  --website-column website_uri \
  --verbose
```
---

## 📧 Step 4 — Draft Emails

```bash
python3 hotel_email_pipeline.py draft-initial \
  --tracker data/fiss_hotels.csv \
  --town "Fiss" \
  --checkin "2027-02-20" \
  --checkout "2027-02-27" \
  --guests "2" \
  --children "1 (5 Jahre)" \
  --sender-name "Your Name"
```

## 📤 Step 5 — Send Emails

```bash
python3 hotel_email_pipeline.py send-drafts \
  --tracker data/fiss_hotels.csv
```

## 📬 Step 6 — Sync Replies

```bash
python3 hotel_email_pipeline.py sync-replies \
  --tracker data/fiss_hotels.csv \
  --model "gemini-3.1-flash-lite-preview" \
  --rpm 10 \
  --verbose
```

## 🔁 Step 7 — Follow-ups

```bash
python3 hotel_email_pipeline.py draft-followups \
  --tracker data/fiss_hotels.csv

python3 hotel_email_pipeline.py send-followups \
  --tracker data/fiss_hotels.csv
```

## 📊 Dashboard

```bash
python3 hotel_email_pipeline.py dashboard \
  --tracker data/fiss_hotels.csv
```

## 🧠 Reprocess Replies (Full Body)

```bash
python3 backfill_full_reply_bodies_gemini.py \
  --tracker data/fiss_hotels.csv \
  --model "gemini-3.1-flash-lite-preview" \
  --rpm 10
```

---

## ⚠️ Important Notes

### Aggregator Filtering

The scraper removes results from aggregator sites (Booking.com, Expedia, Tripadvisor, Airbnb, etc.) and uses fallback search to find official hotel websites.

### CSV Encoding

Excel may save CSV in `cp1252`. Fix if needed:

```bash
iconv -f cp1252 -t utf-8 input.csv > fixed.csv
```

### Rate Limits

If you hit API rate limits, reduce requests per minute:

```bash
--rpm 8
```

---

## 🔒 Security

This repo never includes:

- API keys
- `credentials.json`
- `token.json`
- `.env`
- CSV outputs

Always verify before pushing:

```bash
git status
```

---

## 🧩 Future Improvements

- Web UI dashboard
- Multi-location batching
- Automatic booking comparison
- Email response ranking
- Multilingual templates

---

## 📄 License

MIT

---

## 👤 Author

Denis Savvin
