# ConsultBae – AI Automation Assignment

A working end-to-end pipeline that merges messy real-world data from three sources, automates duplicate detection via n8n, and ships a browser-based audio collection app with metadata extraction.

---

## Quick Start

```bash
# 1. Clone and enter repo
git clone <repo-url>
cd ConsultBae

# 2. Install Python dependencies  (Python 3.10+)
pip install -r requirements.txt

# 3. Run the merge pipeline  →  creates pipeline/consultbae.db
python pipeline/merge.py

# 4. Start the web app
python app/app.py
# → opens at http://localhost:5000
```

**Prerequisites**
- Python 3.10+
- ffmpeg installed and on PATH (`ffmpeg -version` should work)
- n8n Cloud account (free trial) for Task 2 demo

---

## Project Structure

```
ConsultBae/
├── data/                          # Original source CSVs (untouched)
│   ├── source1_naukri_applicants.csv
│   ├── source2_gig_workers.csv
│   └── source3_cbnexus_contacts.csv
├── pipeline/
│   ├── merge.py                   # Task 1 – ETL + dedup + SQLite
│   └── consultbae.db              # Generated after running merge.py
├── n8n/
│   └── duplicate_alert_flow.json  # Task 2 – importable n8n workflow
├── app/
│   ├── app.py                     # Task 3 – Flask audio collection app
│   ├── templates/
│   │   ├── index.html             # Submission form (record + upload)
│   │   └── submissions.html       # All submissions with play button
│   ├── static/style.css
│   └── uploads/                   # Stored audio files (gitignored)
├── requirements.txt
└── README.md
```

---

## Task 1 – Data Merge

### How it works

No single ID is shared across all three sources, so matching happens in two stages:

1. **Normalise** – phone numbers are stripped to a clean 10-digit number (removing `+91`, `91`, `0` prefixes), emails are lowercased, city names are mapped to canonical forms.
2. **Deduplicate** – primary match on normalised phone; secondary match on normalised email. Any hit merges the two records into one, filling in missing fields from whichever source has them. Source priority: source1 > source2 > source3.

**Result:** 100 raw rows → **60 unique person records** in `pipeline/consultbae.db`.

### Database schema

```sql
CREATE TABLE persons (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name         TEXT,
    email             TEXT,
    phone             TEXT,       -- normalised 10-digit
    city              TEXT,       -- canonical city name
    experience_years  REAL,
    current_ctc_lpa   REAL,       -- always in LPA
    applied_date      TEXT,       -- ISO 8601
    skills            TEXT,       -- lowercase, comma-separated, sorted
    skill_category    TEXT,       -- auto-tagged
    gig_rate          TEXT,       -- from source2 (e.g. "1415/hr")
    gig_status        TEXT,       -- active / inactive / paused
    cb_verified       INTEGER,    -- 0/1 boolean from source3
    cb_projects_done  INTEGER,    -- from source3
    sources           TEXT,       -- e.g. "source1,source2"
    data_flags        TEXT        -- issues flagged during ingestion
);

CREATE TABLE audio_submissions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    person_name    TEXT    NOT NULL,
    phone          TEXT    NOT NULL,
    person_id      INTEGER REFERENCES persons(id),
    file_path      TEXT    NOT NULL,
    submitted_at   TEXT    DEFAULT (datetime('now')),
    duration_sec   REAL,
    sample_rate_hz INTEGER,
    bitrate_kbps   REAL,
    loudness_db    REAL,
    noise_quality  TEXT
);
```

---

## Task 2 – n8n Automation

**Flow:** `Webhook → Normalise Contact → Check Duplicate (Flask API) → IF → [Alert | Insert]`

### Import the workflow

1. Go to your n8n Cloud dashboard → **Workflows → Import from file**
2. Select `n8n/duplicate_alert_flow.json`
3. In the **"Check Duplicate"** and **"Insert New Person"** HTTP Request nodes, update the URL from `http://localhost:5000` to your ngrok/public URL
4. In **"Send Duplicate Alert"**, replace the `webhook.site` URL with your own endpoint (or Slack/email)
5. Activate the workflow

### Test it

```bash
# Trigger with a known duplicate (Varun Jain is already in the DB)
curl -X POST https://<your-n8n>.app.n8n.cloud/webhook/check-csv-contact \
  -H "Content-Type: application/json" \
  -d '{"name":"Varun Jain","phone":"9000000263","email":"varun.jain29@example.com","city":"Pune"}'

# Expected response:
# {"status": "duplicate", "matched_on": "phone", "person_id": <id>}
```

---

## Task 3 – Audio Collection App

### Features
- **Submit page** (`/`): Enter name + phone, then **record in browser** (MediaRecorder API, saves WebM) OR **upload a file** (MP3/WAV/OGG/WebM/M4A/FLAC) via drag-and-drop
- **On submit**: audio is saved to `app/uploads/`, metadata is extracted, a record is written to the DB, and the submitter is linked to an existing `persons` record if their phone/name matches
- **Submissions page** (`/submissions`): table of all recordings with duration, sample rate (kHz), bitrate (kbps), loudness (dBFS), quality label, and an in-line play button

### Audio metadata extraction

Uses **pydub + ffmpeg**:

| Property | Method |
|---|---|
| Duration (sec) | `len(AudioSegment) / 1000` |
| Sample rate (Hz) | `AudioSegment.frame_rate` |
| Bitrate (kbps) | `file_size_bits / duration / 1000` |
| Loudness (dBFS) | `AudioSegment.dBFS` (RMS) |
| Quality estimate | Heuristic: > −20 dBFS = clean, −35 to −20 = moderate, < −35 = noisy |

### n8n API endpoints

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/check-duplicate` | POST | Called by n8n; returns `{is_duplicate, matched_on, person}` |
| `/api/add-person` | POST | Called by n8n; inserts a new contact into the DB |

---

## Task 4 – Data Quality Issues Report

All 3 files are intentionally messy. Here is every issue found, with what was done about it.

### Source 1 – `source1_naukri_applicants.csv`

| # | Issue | Example | Fix Applied |
|---|-------|---------|-------------|
| 1 | **Duplicate person, same phone, different email prefix** | Nikhil Chopra appears twice: `alt.nikhil.chopra70@example.com` and `nikhil.chopra70@example.com`, both phone `9000000103` | Detected by normalised phone match; discarded `alt.` email, kept clean email |
| 2 | **Duplicate person, abbreviated name** | `R. Verma` and `Rohit Verma` — identical email `rohit.verma13@mailtest.example.org` and phone `9000000294` | Detected by email + phone match; abbreviated name flagged and non-abbreviated preferred |
| 3 | **CTC unit inconsistency** | Some rows: `417964` (₹ absolute); others: `4.2`, `8.3`, `11.2` (LPA) | Values < 100 treated as LPA; values ≥ 100 divided by 100,000 → all stored as LPA |
| 4 | **Phone format inconsistency** | `+919000000254`, `9000000237`, `09000000287`, `+91-9000000131` | All stripped to 10-digit number via regex |
| 5 | **City name inconsistency** | `GURGAON`, `gurugram`, `Gurugram`, `Bengaluru`, `Bangalore` | Canonical city map applied; `Gurgaon/gurugram → Gurugram`, `Bangalore → Bengaluru` |
| 6 | **6 different date formats** | `24-07-2026`, `2026-08-08`, `01-08-2026`, `7 Jul 2026`, `07/13/2026`, `08/19/2026` | `python-dateutil.parser` with `dayfirst=True` normalises all to ISO 8601 |
| 7 | **Future applied dates** | `22-08-2026`, `21-08-2026` (submitted after today's date at time of writing) | Dates parsed and flagged with `future_applied_date:<date>` in `data_flags`; records kept |

### Source 2 – `source2_gig_workers.csv`

| # | Issue | Example | Fix Applied |
|---|-------|---------|-------------|
| 8 | **Completely blank row** | Row 11 — all 6 fields empty | Detected by `all(v.strip() == '' for v in row.values())`; skipped |
| 9 | **Column-shifted (corrupted) row** | `['react, javascript, mysql', 'ISHA.CHOPRA95@...', 'Isha Chopra', '1406/hr', 'Pune', 'active']` — skill_tags ended up in the email_id column | Detected by checking if `email_id` contains commas and no `@` symbol; skipped as duplicate |
| 10 | **Email in ALL CAPS** | `ISHA.CHOPRA95@MAILTEST.EXAMPLE.ORG`, `VARUN.SAXENA21@EXAMPLE.IN` | `email.lower()` applied to all |
| 11 | **Rate in mixed units** | `1415/hr` vs `15k/month` vs `73k/month` | Stored as-is (string); no conversion — units cannot be compared without a standard working-hours assumption |
| 12 | **Status in mixed case** | `Active`, `ACTIVE`, `active`, `paused`, `Inactive` | Mapped to canonical lowercase: `active / inactive / paused` |
| 13 | **Skill tags lowercase vs. source1 title-case** | source2: `"n8n, web scraping"` vs source1: `"n8n, Web Scraping"` | `norm_skills()` lowercases and deduplicates before storing; cross-source skill merges are clean |

### Source 3 – `source3_cbnexus_contacts.csv`

| # | Issue | Example | Fix Applied |
|---|-------|---------|-------------|
| 14 | **Duplicate header row mid-file** | Row 15 repeats `Name,Phone Number,City,Verified,Projects Completed` | Detected by checking if `row[0].strip() == 'Name'`; skipped |
| 15 | **Phone number format inconsistency** | `9000000268`, `919000000231`, `+91-9000000131` | Same `norm_phone()` function strips to 10 digits |
| 16 | **Name in ALL CAPS** | `RITU SHARMA`, `RAHUL MALHOTRA`, `KARAN BHATIA` | `.title()` applied after collapsing whitespace |
| 17 | **Verified field inconsistent** | `Y`, `yes`, `No`, `N`, `Yes` | Mapped to `1` (yes) or `0` (no) |
| 18 | **City name inconsistency** | `gurugram`, `GURGAON`, `Gurgaon` | Same canonical city map |
| 19 | **Two Arjun Mehta records** | Phones `+91-9000000131` and `9000000272` — different 10-digit numbers | These are genuinely different people; kept as separate records. The first (`9000000131`) also appears in source1 and is correctly merged. |
| 20 | **Two Deepak Nair records in source2** | `DEEPAK.NAIR44@EXAMPLE.COM` (Bengaluru) and `DEEPAK.NAIR57@EXAMPLE.IN` (New Delhi) — different emails, different cities | Genuinely different people (different email domains); kept as separate records |

---

## Task 5 – Stretch: Scale to 5,000 Workers in a Weekend

**What breaks first, and what I'd fix before launch.**

### The bottlenecks (in order of how fast they'd hurt)

**1. File storage (immediate)**  
5,000 workers uploading ~1–3 MB audio files each = 5–15 GB hitting `app/uploads/` over 48 hours. A single server's disk fills up fast, and every restart would wipe uploads if on a container. **Fix:** Move uploads to object storage on day one — S3, GCS, or Cloudflare R2. Store only the object key in the DB, not the path.

**2. Audio processing blocking the web server (within hours)**  
Right now, `extract_audio_metadata()` runs synchronously inside the Flask request handler. pydub decodes the entire file before returning. At 5,000 submissions this blocks the server for seconds per upload. **Fix:** Move audio analysis to a task queue (Celery + Redis, or RQ). The upload endpoint saves the file and enqueues the job; a worker process picks it up and writes metadata back to the DB asynchronously.

**3. SQLite write contention (at ~50+ concurrent users)**  
SQLite handles one writer at a time. Concurrent uploads will start seeing `database is locked` errors. **Fix:** Migrate to PostgreSQL before launch. The schema is identical; it's a drop-in change for the connection string.

**4. Duplicate submissions from the same worker**  
No guard against a worker hitting Submit twice (network blip, impatient double-tap). **Fix:** Add a unique constraint on `(phone, DATE(submitted_at))` and return a "you already submitted today" message on conflict. Alternatively, a short-lived Redis key per phone as a distributed lock.

**5. Browser recording compatibility**  
MediaRecorder produces WebM on Chrome but Safari outputs MP4/AAC. Some older Android browsers don't support MediaRecorder at all. **Fix:** Add a `mimeType` negotiation fallback (`MediaRecorder.isTypeSupported()`), and include a plain file-upload fallback as the primary path (which the app already does).

**6. Cost**  
5,000 files × 2 MB avg = 10 GB storage + egress for playback. On S3 standard + CloudFront, that's roughly $0.25/month storage + $0.85 per 1,000 plays. Totally manageable. The processing queue (a single t3.micro Celery worker) adds ~$8/month. Total well under $20/month.

**What I wouldn't change:**  
The Flask + SQLite stack is fine for a weekend launch with a queue in front of it. I'd resist the urge to rewrite in FastAPI or add Kubernetes — the complexity cost outweighs the performance gain at this scale.

---

## Stuck Log

Three places where I genuinely had to figure things out:

**1. Matching people across sources with no shared ID**  
My first instinct was fuzzy name matching (fuzzywuzzy/RapidFuzz). I started down that path and quickly hit cases where two different people share a last name (two Deepak Nairs, two Arjun Mehtas). Fuzzy name matching gave false positives immediately. I searched for "entity resolution without shared key" and landed on the pattern of using phone as a surrogate primary key after normalisation. The key insight I rejected: matching on full name + city — too many name variations ("R. Verma" vs "Rohit Verma") and city inconsistencies would have caused missed merges. Normalising phones first, then emails as a fallback, turned out to be clean and deterministic.

**2. pydub's dBFS returning -Infinity for silent audio**  
When I first tested the metadata extractor with a nearly-silent test file, `audio.dBFS` returned `-inf` (negative infinity), which crashed the SQLite insert because SQLite doesn't store infinity as a REAL. I searched "pydub dBFS negative infinity" and found this is pydub's documented behaviour for completely silent audio. Fixed by wrapping in a try/except and checking for `math.isinf(loudness)` before inserting — storing `None` for silent/corrupt files and labelling quality as `"extraction-failed"`.

**3. n8n Cloud can't directly query a local SQLite file**  
I initially planned to use n8n's community SQLite node to query the database directly from the workflow. Discovered quickly that n8n Cloud runs on their servers, not my machine — it can't reach `localhost:5000`, let alone a local file. I rejected the idea of exporting the DB to a cloud service just for this demo. The cleaner solution: expose `/api/check-duplicate` as a REST endpoint in the Flask app (which is already running), and have n8n call that via HTTP Request. This actually makes the architecture better — the automation doesn't need to know anything about the database internals, just the API contract.

---

## License

MIT
