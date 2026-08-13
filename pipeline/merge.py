#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
"""
ConsultBae Data Merge Pipeline  –  Task 1
==========================================
Ingests all 3 source CSV files, cleans messy/inconsistent data,
deduplicates people across sources (no shared ID – matched on
normalised phone, then normalised email), and writes a single
clean SQLite database with two tables:
  • persons           – master merged contact record
  • audio_submissions – created by the Flask app (schema seeded here)

Run:
    python pipeline/merge.py

Outputs:
    pipeline/consultbae.db
"""

import csv
import os
import re
import sqlite3
from datetime import datetime, date

from dateutil import parser as dateparser

# ── Paths ─────────────────────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH  = os.path.join(BASE_DIR, "pipeline", "consultbae.db")

SRC1 = os.path.join(DATA_DIR, "source1_naukri_applicants.csv")
SRC2 = os.path.join(DATA_DIR, "source2_gig_workers.csv")
SRC3 = os.path.join(DATA_DIR, "source3_cbnexus_contacts.csv")

# ── City canonical map ─────────────────────────────────────────────────────────
CITY_MAP = {
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "gurugram":  "Gurugram",
    "gurgaon":   "Gurugram",
    "noida":     "Noida",
    "pune":      "Pune",
    "delhi":     "New Delhi",
    "new delhi": "New Delhi",
    "delhi ncr": "Delhi NCR",
}


# ── Normalisation helpers ──────────────────────────────────────────────────────

def norm_phone(raw: str) -> str:
    """
    Strip country code / leading zero → 10-digit number.
    Returns '' if the result is not exactly 10 digits.

    Handles:
      +919000000254  →  9000000254
      919000000254   →  9000000254
      09000000254    →  9000000254
      9000000254     →  9000000254
      +91-9000000131 →  9000000131
    """
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw.strip())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def norm_email(raw: str) -> str:
    return raw.strip().lower()


def norm_name(raw: str) -> str:
    return " ".join(raw.strip().split()).title()


def norm_city(raw: str) -> str:
    if not raw:
        return ""
    key = raw.strip().lower().rstrip()
    return CITY_MAP.get(key, raw.strip().title())


def norm_skills(raw: str) -> str:
    """
    Lowercase all skills, deduplicate, sort alphabetically.
    Makes skills from source1 (title-case) and source2 (lowercase) identical.
    """
    if not raw:
        return ""
    parts = [s.strip().lower() for s in raw.split(",") if s.strip()]
    return ", ".join(sorted(set(parts)))


def norm_status(raw: str) -> str:
    s = raw.strip().lower()
    mapping = {"active": "active", "inactive": "inactive", "paused": "paused"}
    return mapping.get(s, s)


def norm_verified(raw: str) -> int | None:
    """Y/yes/N/No → 1/0"""
    v = raw.strip().lower()
    if v in ("y", "yes", "1", "true"):
        return 1
    if v in ("n", "no", "0", "false"):
        return 0
    return None


def norm_ctc(raw: str) -> float | None:
    """
    CTC is stored inconsistently:
      – Some rows have the full salary in ₹ (e.g. 417964, 806661)
      – Some rows have LPA directly (e.g. 4.2, 8.3, 11.2)
    Heuristic: value < 100  → already LPA; value ≥ 100 → divide by 100 000.
    """
    if not raw:
        return None
    try:
        val = float(raw)
        if val <= 0:
            return None
        return round(val, 2) if val < 100 else round(val / 100_000, 2)
    except (ValueError, TypeError):
        return None


def norm_date(raw: str) -> str | None:
    """
    Parse any of the 6 date formats used in source1 → ISO 8601 (YYYY-MM-DD).
    Flags future dates but still keeps them.
    """
    if not raw or not raw.strip():
        return None
    try:
        dt = dateparser.parse(raw.strip(), dayfirst=True)
        if dt is None:
            return None
        iso = dt.strftime("%Y-%m-%d")
        return iso
    except Exception:
        return None


def tag_category(skills: str) -> str:
    """
    Assign one skill category label based on the normalised skills string.
    Used for Task 2's LLM-tag style auto-classification.
    """
    s = set(x.strip() for x in skills.lower().split(","))
    scores = {
        "automation-heavy": len(s & {"n8n", "zapier", "make", "automation", "power automate"}),
        "ai-ml":            len(s & {"langchain", "ml", "openai", "pytorch", "tensorflow", "llm"}),
        "web-dev":          len(s & {"react", "javascript", "typescript", "html", "css", "vue", "angular"}),
        "data":             len(s & {"pandas", "sql", "mysql", "mongodb", "postgresql", "spark", "databricks"}),
        "devops-api":       len(s & {"docker", "kubernetes", "fastapi", "rest apis", "aws", "gcp", "azure"}),
        "web-scraping":     len(s & {"selenium", "web scraping", "beautifulsoup", "scrapy", "playwright"}),
    }
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "general"


# ── Source parsers ────────────────────────────────────────────────────────────

def parse_source1() -> list[dict]:
    """
    Naukri applicants.
    Known issues handled here:
      1. Two Nikhil Chopra rows – same phone (9000000103) but email differs
         (alt.nikhil.chopra70@ vs nikhil.chopra70@).  The 'alt.' email is the
         duplicate; we keep the cleaner email.
      2. R. Verma and Rohit Verma – same email + phone; 'R. Verma' is the
         abbreviated duplicate.
      3. CTC unit inconsistency (₹ vs LPA) → normalised via norm_ctc().
      4. Six different date formats → normalised via norm_date().
      5. Future Applied Dates → flagged but retained.
      6. Phone formatting inconsistencies → norm_phone().
      7. City case inconsistencies → norm_city().
    """
    records = []
    seen_phones: dict[str, int] = {}   # phone → index in records

    with open(SRC1, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name  = norm_name(row.get("Full Name", ""))
            email = norm_email(row.get("Email", ""))
            phone = norm_phone(row.get("Phone", ""))
            city  = norm_city(row.get("City", ""))
            exp   = row.get("Experience (Years)", "").strip()
            ctc   = norm_ctc(row.get("Current CTC", ""))
            raw_date = row.get("Applied Date", "").strip()
            iso_date = norm_date(raw_date)
            skills = norm_skills(row.get("Skills", ""))

            flags = []

            # Flag future applied dates
            if iso_date:
                try:
                    applied = datetime.strptime(iso_date, "%Y-%m-%d").date()
                    if applied > date.today():
                        flags.append(f"future_applied_date:{iso_date}")
                except ValueError:
                    pass

            # Flag CTC anomaly (suspiciously small ₹ value)
            raw_ctc_str = row.get("Current CTC", "").strip()
            try:
                raw_ctc_f = float(raw_ctc_str)
                if 0 < raw_ctc_f < 100:
                    flags.append("ctc_was_lpa")
            except (ValueError, TypeError):
                pass

            # Flag abbreviated name (single initial like "R.")
            if re.match(r"^[A-Z]\.", name.split()[0]):
                flags.append("abbreviated_name")

            rec = {
                "full_name":        name,
                "email":            email,
                "phone":            phone,
                "city":             city,
                "experience_years": float(exp) if exp else None,
                "current_ctc_lpa":  ctc,
                "applied_date":     iso_date,
                "skills":           skills,
                "skill_category":   tag_category(skills),
                "gig_rate":         None,
                "gig_status":       None,
                "cb_verified":      None,
                "cb_projects_done": None,
                "sources":          "source1",
                "data_flags":       "; ".join(flags) if flags else None,
            }

            # ── Dedup within source1 by phone ───────────────────────────────
            if phone and phone in seen_phones:
                # Merge: prefer longer/cleaner name; keep first email unless
                # current one has no 'alt.' prefix.
                existing_idx = seen_phones[phone]
                existing = records[existing_idx]

                # "alt." email prefix → this row is the alt; keep cleaner email
                if "alt." in email:
                    pass  # discard current row's email
                else:
                    existing["email"] = email   # prefer non-alt email

                # Prefer non-abbreviated name
                if "abbreviated_name" not in (existing.get("data_flags") or ""):
                    pass  # existing is fine
                else:
                    existing["full_name"] = name

                # Merge flags
                merged_flags = set(filter(None, [existing.get("data_flags"), "; ".join(flags)]))
                merged_flags.add("intra_source1_duplicate")
                existing["data_flags"] = "; ".join(merged_flags)
                # Do NOT append as new record
            else:
                if phone:
                    seen_phones[phone] = len(records)
                records.append(rec)

    print(f"  Source1: {len(records)} records after intra-source dedup")
    return records


def parse_source2() -> list[dict]:
    """
    Gig workers.
    Known issues handled here:
      8.  Blank row → skipped.
      9.  Column-shifted (corrupted) Isha Chopra row → detected and skipped.
      10. Email in mixed case → norm_email().
      11. Rate in mixed units (1415/hr, 15k/month) → stored as-is (no conversion).
      12. Status mixed case → norm_status().
      13. skill_tags all lowercase vs source1 title-case → norm_skills() aligns both.
    """
    records = []
    HEADER = {"email_id", "worker_name", "rate", "location", "status", "skill_tags"}

    with open(SRC2, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            # Issue 8: blank rows
            if all(v.strip() == "" for v in row.values()):
                print("    [SKIP] Blank row in source2")
                continue

            email = norm_email(row.get("email_id", ""))

            # Issue 9: detect column-shifted row
            # The corrupted Isha Chopra row has skills in the email_id column
            if "," in email and "@" not in email:
                print(f"    [SKIP] Column-shifted row in source2 (email_id='{email[:40]}...')")
                continue

            name     = norm_name(row.get("worker_name", ""))
            location = norm_city(row.get("location", ""))
            status   = norm_status(row.get("status", ""))
            rate     = row.get("rate", "").strip()
            skills   = norm_skills(row.get("skill_tags", ""))

            rec = {
                "full_name":        name,
                "email":            email,
                "phone":            None,   # source2 has no phone column
                "city":             location,
                "experience_years": None,
                "current_ctc_lpa":  None,
                "applied_date":     None,
                "skills":           skills,
                "skill_category":   tag_category(skills),
                "gig_rate":         rate,
                "gig_status":       status,
                "cb_verified":      None,
                "cb_projects_done": None,
                "sources":          "source2",
                "data_flags":       None,
            }
            records.append(rec)

    print(f"  Source2: {len(records)} records after filtering")
    return records


def parse_source3() -> list[dict]:
    """
    CBNexus contacts.
    Known issues handled here:
      14. Duplicate header row at row 15 → detected and skipped.
      15. Phone inconsistencies (+91-, 91 prefix, no prefix) → norm_phone().
      16. Name casing (ALL CAPS) → norm_name().
      17. Verified field (Y/yes/N/No) → norm_verified() → 0/1.
      18. City inconsistencies → norm_city().
      19. Two different Arjun Mehta records (different phones) → kept separate.
    """
    records = []

    with open(SRC3, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        first_row = True
        header = []
        for row in reader:
            if first_row:
                header = [h.strip() for h in row]
                first_row = False
                continue
            # Issue 14: duplicate header row check
            if row and row[0].strip() in ("Name", "Full Name"):
                print("    [SKIP] Duplicate header row in source3")
                continue
            if not any(v.strip() for v in row):
                continue

            # Map by position using header
            d = dict(zip(header, row))

            name     = norm_name(d.get("Name", ""))
            phone    = norm_phone(d.get("Phone Number", ""))
            city     = norm_city(d.get("City", ""))
            verified = norm_verified(d.get("Verified", ""))
            projects = d.get("Projects Completed", "").strip()

            rec = {
                "full_name":        name,
                "email":            None,   # source3 has no email column
                "phone":            phone,
                "city":             city,
                "experience_years": None,
                "current_ctc_lpa":  None,
                "applied_date":     None,
                "skills":           None,
                "skill_category":   None,
                "gig_rate":         None,
                "gig_status":       None,
                "cb_verified":      verified,
                "cb_projects_done": int(projects) if projects.isdigit() else None,
                "sources":          "source3",
                "data_flags":       None,
            }
            records.append(rec)

    print(f"  Source3: {len(records)} records after filtering")
    return records


# ── Cross-source merge ─────────────────────────────────────────────────────────

def merge_into(master: dict, incoming: dict) -> None:
    """
    Merge `incoming` record into `master` in-place.
    For each field: if master has None/empty and incoming has a value, adopt it.
    For sources: append the new source label.
    For skills: union and re-sort.
    """
    for key in master:
        if key in ("sources", "data_flags", "skills", "skill_category"):
            continue
        if master[key] in (None, "") and incoming.get(key) not in (None, ""):
            master[key] = incoming[key]

    # Merge skills
    s1 = set(x.strip() for x in (master.get("skills") or "").split(",") if x.strip())
    s2 = set(x.strip() for x in (incoming.get("skills") or "").split(",") if x.strip())
    merged_skills = sorted(s1 | s2)
    if merged_skills:
        master["skills"] = ", ".join(merged_skills)
        master["skill_category"] = tag_category(master["skills"])

    # Merge sources
    existing_sources = set((master.get("sources") or "").split(","))
    new_sources = set((incoming.get("sources") or "").split(","))
    master["sources"] = ",".join(sorted(existing_sources | new_sources))

    # Merge flags
    f1 = master.get("data_flags") or ""
    f2 = incoming.get("data_flags") or ""
    combined = "; ".join(filter(None, [f1, f2]))
    master["data_flags"] = combined if combined else None


def deduplicate(all_records: list[dict]) -> list[dict]:
    """
    Merge all records across sources.
    Priority: match on normalised phone (primary), then normalised email (secondary).
    A person found in multiple sources becomes ONE record.
    """
    phone_index: dict[str, int] = {}   # 10-digit phone → master list index
    email_index: dict[str, int] = {}   # lowercase email → master list index
    masters: list[dict] = []

    for rec in all_records:
        phone = rec.get("phone") or ""
        email = rec.get("email") or ""

        match_idx = None

        if phone and phone in phone_index:
            match_idx = phone_index[phone]
        elif email and email in email_index:
            match_idx = email_index[email]

        if match_idx is not None:
            merge_into(masters[match_idx], rec)
            # Ensure both phone and email are indexed after merge
            if phone and phone not in phone_index:
                phone_index[phone] = match_idx
            if email and email not in email_index:
                email_index[email] = match_idx
        else:
            idx = len(masters)
            masters.append(dict(rec))
            if phone:
                phone_index[phone] = idx
            if email:
                email_index[email] = idx

    return masters


# ── Database ──────────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS persons (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name         TEXT,
    email             TEXT,
    phone             TEXT,
    city              TEXT,
    experience_years  REAL,
    current_ctc_lpa   REAL,
    applied_date      TEXT,
    skills            TEXT,
    skill_category    TEXT,
    gig_rate          TEXT,
    gig_status        TEXT,
    cb_verified       INTEGER,
    cb_projects_done  INTEGER,
    sources           TEXT,
    data_flags        TEXT,
    created_at        TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS audio_submissions (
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
"""

INSERT_SQL = """
INSERT INTO persons (
    full_name, email, phone, city,
    experience_years, current_ctc_lpa, applied_date,
    skills, skill_category,
    gig_rate, gig_status,
    cb_verified, cb_projects_done,
    sources, data_flags
) VALUES (
    :full_name, :email, :phone, :city,
    :experience_years, :current_ctc_lpa, :applied_date,
    :skills, :skill_category,
    :gig_rate, :gig_status,
    :cb_verified, :cb_projects_done,
    :sources, :data_flags
)
"""


def write_database(records: list[dict]) -> None:
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)

    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    con.executemany(INSERT_SQL, records)
    con.commit()

    # Quick sanity check
    cur = con.execute("SELECT COUNT(*) FROM persons")
    count = cur.fetchone()[0]
    print(f"\n[OK] Database written: {DB_PATH}")
    print(f"  Total unique person records: {count}")

    # Show source breakdown
    cur = con.execute("""
        SELECT sources, COUNT(*) as n
        FROM persons
        GROUP BY sources
        ORDER BY n DESC
    """)
    print("\n  Records by source combination:")
    for row in cur.fetchall():
        print(f"    {row[0]:30s} → {row[1]}")

    # Show skill category breakdown
    cur = con.execute("""
        SELECT skill_category, COUNT(*) as n
        FROM persons
        GROUP BY skill_category
        ORDER BY n DESC
    """)
    print("\n  Records by skill category:")
    for row in cur.fetchall():
        print(f"    {(row[0] or 'untagged'):25s} → {row[1]}")

    con.close()


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    print("ConsultBae Data Merge Pipeline")
    print("=" * 40)

    print("\n[1] Parsing source files…")
    src1 = parse_source1()
    src2 = parse_source2()
    src3 = parse_source3()

    all_records = src1 + src2 + src3
    print(f"\n  Total before cross-source dedup: {len(all_records)}")

    print("\n[2] Deduplicating across sources…")
    merged = deduplicate(all_records)
    print(f"  Unique persons after merge: {len(merged)}")

    print("\n[3] Writing to SQLite…")
    write_database(merged)

    print("\nDone. Run `python app/app.py` to start the web app.\n")


if __name__ == "__main__":
    main()
