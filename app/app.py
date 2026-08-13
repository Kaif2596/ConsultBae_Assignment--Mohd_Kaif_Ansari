#!/usr/bin/env python3
"""
ConsultBae Audio Collection App  –  Task 3
==========================================
NOTE: If ffmpeg/ffprobe are not on the process PATH (common on Windows when
      PATH was set after this process started), we auto-detect them from the
      Windows system PATH registry key at startup.

Routes:
  GET  /                    – submission form (record or upload)
  POST /submit              – handle audio submission + extract metadata
  GET  /submissions         – list all submissions with play button
  GET  /audio/<filename>    – serve stored audio file

  GET  /api/check-duplicate – used by n8n Task 2 automation
  POST /api/add-person      – used by n8n Task 2 automation

Run:
    python app/app.py
"""

import os
import sys
import json
import sqlite3
import traceback
from datetime import datetime

from flask import (
    Flask, request, jsonify, render_template,
    redirect, url_for, send_from_directory, abort
)

# ── Auto-inject ffmpeg PATH (Windows: reads System PATH from registry) ─────────
def _inject_ffmpeg_path():
    """
    On Windows, PATH changes made via System Properties are written to the
    registry but aren't reflected in the current process. Read it directly
    and prepend any ffmpeg-containing dirs to os.environ['PATH'].
    """
    import platform
    if platform.system() != "Windows":
        return
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
        )
        sys_path, _ = winreg.QueryValueEx(key, "Path")
        winreg.CloseKey(key)
        for entry in sys_path.split(";"):
            entry = entry.strip()
            if entry and "ffmpeg" in entry.lower() and entry not in os.environ.get("PATH", ""):
                os.environ["PATH"] = entry + ";" + os.environ.get("PATH", "")
    except Exception:
        pass  # Non-fatal: ffmpeg lookup will fall back to shutil.which

_inject_ffmpeg_path()

# ── Paths ─────────────────────────────────────────────────────────────────────
BASE_DIR    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH     = os.path.join(BASE_DIR, "pipeline", "consultbae.db")
UPLOAD_DIR  = os.path.join(BASE_DIR, "app", "uploads")
TEMPLATE_DIR = os.path.join(BASE_DIR, "app", "templates")
STATIC_DIR   = os.path.join(BASE_DIR, "app", "static")

os.makedirs(UPLOAD_DIR, exist_ok=True)

ALLOWED_EXTENSIONS = {".mp3", ".wav", ".ogg", ".webm", ".m4a", ".flac", ".aac"}

app = Flask(
    __name__,
    template_folder=TEMPLATE_DIR,
    static_folder=STATIC_DIR,
)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB max upload


# ── Database helpers ──────────────────────────────────────────────────────────

def get_db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def find_person_id(phone: str, name: str) -> int | None:
    """Try to link an audio submission to an existing person record."""
    con = get_db()
    # Normalise phone to 10 digits
    import re
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]

    row = None
    if digits and len(digits) == 10:
        row = con.execute(
            "SELECT id FROM persons WHERE phone = ?", (digits,)
        ).fetchone()

    if not row and name:
        row = con.execute(
            "SELECT id FROM persons WHERE full_name LIKE ?",
            (f"%{name.strip()}%",)
        ).fetchone()

    con.close()
    return row["id"] if row else None


# ── Audio metadata extraction ─────────────────────────────────────────────────

def extract_audio_metadata(file_path: str) -> dict:
    """
    Use ffprobe (part of ffmpeg) to extract audio metadata.
    Extracts: duration, sample_rate, bitrate, and loudness (via ffmpeg ebur128).
    Calculates a heuristic noise/quality label from loudness.
    """
    import subprocess, json, shutil

    result = {
        "duration_sec":   None,
        "sample_rate_hz": None,
        "bitrate_kbps":   None,
        "loudness_db":    None,
        "noise_quality":  "extraction-failed",
    }

    ffprobe = shutil.which("ffprobe") or "ffprobe"
    ffmpeg  = shutil.which("ffmpeg")  or "ffmpeg"

    # ── Step 1: basic stream info via ffprobe ────────────────────────────────
    try:
        probe_cmd = [
            ffprobe, "-v", "quiet",
            "-print_format", "json",
            "-show_streams", "-show_format",
            file_path,
        ]
        probe_out = subprocess.check_output(probe_cmd, stderr=subprocess.STDOUT, timeout=15)
        info = json.loads(probe_out)

        fmt = info.get("format", {})
        duration = float(fmt.get("duration", 0) or 0)
        bit_rate  = float(fmt.get("bit_rate",  0) or 0)
        result["duration_sec"]   = round(duration, 2)
        result["bitrate_kbps"]   = round(bit_rate / 1000, 1) if bit_rate else None

        for stream in info.get("streams", []):
            if stream.get("codec_type") == "audio":
                result["sample_rate_hz"] = int(stream.get("sample_rate", 0) or 0) or None
                # Prefer stream-level bitrate if format-level was missing
                if not result["bitrate_kbps"] and stream.get("bit_rate"):
                    result["bitrate_kbps"] = round(float(stream["bit_rate"]) / 1000, 1)
                break
    except Exception as e:
        print(f"[WARN] ffprobe failed: {e}")
        # Fall back to file-size estimate
        try:
            size = os.path.getsize(file_path)
            result["bitrate_kbps"] = round(size * 8 / 1000, 1)
        except Exception:
            pass

    # ── Step 2: loudness via ffmpeg ebur128 filter ───────────────────────────
    try:
        loud_cmd = [
            ffmpeg, "-i", file_path,
            "-af", "ebur128=peak=true",
            "-f", "null", "-",
        ]
        loud_out = subprocess.run(
            loud_cmd, capture_output=True, text=True, timeout=30
        )
        # ebur128 writes to stderr; look for Integrated loudness line
        for line in loud_out.stderr.splitlines():
            if "I:" in line and "LUFS" in line:
                parts = line.strip().split()
                for i, p in enumerate(parts):
                    if p == "I:" and i + 1 < len(parts):
                        try:
                            result["loudness_db"] = round(float(parts[i + 1]), 2)
                        except ValueError:
                            pass
                        break
                if result["loudness_db"] is not None:
                    break
    except Exception as e:
        print(f"[WARN] ffmpeg ebur128 failed: {e}")

    # ── Step 3: quality heuristic ────────────────────────────────────────────
    ld = result["loudness_db"]
    if ld is None:
        result["noise_quality"] = "extraction-failed"
    elif ld > -6:
        result["noise_quality"] = "too-loud (clipping risk)"
    elif ld > -20:
        result["noise_quality"] = "clean"
    elif ld > -35:
        result["noise_quality"] = "moderate"
    else:
        result["noise_quality"] = "noisy / very quiet"

    return result


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/submit", methods=["POST"])
def submit():
    name  = request.form.get("name", "").strip()
    phone = request.form.get("phone", "").strip()

    if not name or not phone:
        return render_template("index.html", error="Name and phone are required.")

    # Accept either uploaded file or recorded blob
    audio_file = request.files.get("audio_file") or request.files.get("audio_blob")
    if not audio_file or audio_file.filename == "":
        return render_template("index.html", error="Please record or upload an audio file.")

    # Determine file extension
    original_filename = audio_file.filename or "recording.webm"
    ext = os.path.splitext(original_filename)[1].lower()
    if not ext:
        ext = ".webm"  # default for browser MediaRecorder blobs
    if ext not in ALLOWED_EXTENSIONS:
        return render_template("index.html", error=f"File type '{ext}' is not supported.")

    # Save file with a unique timestamped name
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_name = "".join(c if c.isalnum() else "_" for c in name.lower())
    filename  = f"{safe_name}_{timestamp}{ext}"
    file_path = os.path.join(UPLOAD_DIR, filename)
    audio_file.save(file_path)

    # Extract metadata
    meta = extract_audio_metadata(file_path)

    # Link to existing person if possible
    person_id = find_person_id(phone, name)

    # Write to DB
    con = get_db()
    con.execute(
        """
        INSERT INTO audio_submissions
            (person_name, phone, person_id, file_path,
             duration_sec, sample_rate_hz, bitrate_kbps, loudness_db, noise_quality)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            name, phone, person_id, filename,
            meta["duration_sec"], meta["sample_rate_hz"],
            meta["bitrate_kbps"], meta["loudness_db"], meta["noise_quality"],
        ),
    )
    con.commit()
    con.close()

    return redirect(url_for("submissions"))


@app.route("/submissions")
def submissions():
    con = get_db()
    rows = con.execute(
        """
        SELECT id, person_name, phone, submitted_at,
               duration_sec, sample_rate_hz, bitrate_kbps,
               loudness_db, noise_quality, file_path
        FROM   audio_submissions
        ORDER  BY submitted_at DESC
        """
    ).fetchall()
    con.close()
    return render_template("submissions.html", submissions=rows)


@app.route("/audio/<path:filename>")
def serve_audio(filename):
    return send_from_directory(UPLOAD_DIR, filename)


# ── n8n API endpoints (Task 2) ────────────────────────────────────────────────

@app.route("/api/check-duplicate", methods=["GET", "POST"])
def check_duplicate():
    """
    Called by the n8n automation when a new contact CSV row arrives.
    Accepts JSON: { "phone": "...", "email": "..." }
    Returns:      { "is_duplicate": true/false, "matched_on": "phone|email|none", "person": {...} }
    """
    import re

    data  = request.get_json(force=True, silent=True) or {}
    phone = data.get("phone", "")
    email = (data.get("email", "") or "").strip().lower()

    # Normalise phone
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    norm_phone = digits if len(digits) == 10 else ""

    con = get_db()
    person = None
    matched_on = "none"

    if norm_phone:
        row = con.execute(
            "SELECT * FROM persons WHERE phone = ?", (norm_phone,)
        ).fetchone()
        if row:
            person = dict(row)
            matched_on = "phone"

    if not person and email:
        row = con.execute(
            "SELECT * FROM persons WHERE email = ?", (email,)
        ).fetchone()
        if row:
            person = dict(row)
            matched_on = "email"

    con.close()

    return jsonify({
        "is_duplicate": person is not None,
        "matched_on":   matched_on,
        "person":       person,
    })


@app.route("/api/add-person", methods=["POST"])
def add_person():
    """
    Called by the n8n automation to add a brand-new person to the DB.
    Accepts JSON with any subset of person fields.
    """
    data = request.get_json(force=True, silent=True) or {}

    import re
    phone = data.get("phone", "")
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    norm_phone = digits if len(digits) == 10 else None

    con = get_db()
    con.execute(
        """
        INSERT INTO persons
            (full_name, email, phone, city, experience_years,
             current_ctc_lpa, skills, skill_category, sources, data_flags)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            data.get("full_name"),
            (data.get("email", "") or "").lower() or None,
            norm_phone,
            data.get("city"),
            data.get("experience_years"),
            data.get("current_ctc_lpa"),
            data.get("skills"),
            data.get("skill_category", "general"),
            data.get("sources", "api"),
            data.get("data_flags"),
        ),
    )
    new_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.commit()
    con.close()

    return jsonify({"success": True, "new_person_id": new_id}), 201


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not os.path.exists(DB_PATH):
        print(f"[ERROR] Database not found at {DB_PATH}")
        print("        Please run: python pipeline/merge.py")
        sys.exit(1)
    print(f"[INFO] Using database: {DB_PATH}")
    print(f"[INFO] Uploads directory: {UPLOAD_DIR}")
    print("[INFO] Starting Flask on http://localhost:5000")
    app.run(debug=True, port=5000)
