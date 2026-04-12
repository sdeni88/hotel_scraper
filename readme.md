cat > README.md << 'EOF'
# 🏨 Hotel Outreach Pipeline

End-to-end Python toolkit to:

- discover hotels via Google Places API
- extract contact details
- send outreach emails via Gmail
- track replies and availability
- interpret responses using Gemini (LLM)
- manage follow-ups automatically

Designed for real-world workflows like checking availability across many hotels quickly.

---

## 🚀 Features

### 🏨 Hotel Discovery
- Search hotels using Google Places API
- Extract:
  - name
  - address
  - website
  - phone
  - rating
  - price level

### 📧 Email Automation
- Draft Gmail emails
- Send in batch
- Avoid duplicate outreach
- Track Gmail thread IDs automatically

### 📬 Reply Tracking
- Sync replies from Gmail
- Works even if hotels reply as new emails
- Extract full email body

### 🧠 AI Interpretation (Gemini)
- Detect availability, pricing, and room details
- Normalize into structured CSV

### 🔁 Follow-ups
- Auto-draft and send follow-ups

### 📊 Dashboard
- Overview of outreach and responses

---

## ⚙️ Setup

```bash
git clone https://github.com/YOUR_USERNAME/hotel-scraper.git
cd hotel-scraper
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt



🔑 Configuration
export GEMINI_API_KEY="your_key"
export GOOGLE_MAPS_API_KEY="your_key"

Gmail requires:

credentials.json
token.json (auto-generated)


🏨 Discover Hotels
python3 scrape_hotels_google_places.py \
  --town "Fiss, Austria" \
  --csv data/fiss_hotels.csv \
  --radius 800 \
  --overlap 0.45 \
  --region AT \
  --language de


📧 Draft Emails
python3 hotel_email_pipeline.py draft-initial \
  --tracker data/fiss_hotels.csv \
  --town "Fiss" \
  --checkin "2027-02-20" \
  --checkout "2027-02-27" \
  --guests "2" \
  --children "1 (5 Jahre)" \
  --sender-name "John Smith"

📤 Send Emails
python3 hotel_email_pipeline.py send-drafts --tracker data/fiss_hotels.csv

📬 Sync Replies
python3 hotel_email_pipeline.py sync-replies \
  --tracker data/fiss_hotels.csv \
  --model "gemini-3.1-flash-lite-preview" \
  --rpm 10

📊 Dashboard
python3 hotel_email_pipeline.py dashboard --tracker data/fiss_hotels.csv


