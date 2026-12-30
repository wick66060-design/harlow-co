#!/usr/bin/env python3
"""
Harlow & Co. — salon server.

Serves the static landing site plus:
  * booking system with Telebirr payment + receipt upload
  * receipt verification (format, uniqueness, amount, OCR forensics, optional live API)
  * customer -> stylist assignment
  * stylist login page + stylist dashboard + attendance QR + customer pass scanner
  * admin dashboard with customer / revenue / graphical attendance analytics and QR check-in

Run:  python3 server.py [port]     (default 8001)
"""

import base64
import datetime as dt
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
RECEIPTS = DATA / "receipts"
WEB = ROOT / "web"
DB_PATH = DATA / "salon.db"
CONFIG_PATH = ROOT / "config.json"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8001"))

DEFAULT_CONFIG = {
    "merchant": {"name": "HARLOW & CO.", "phone": "", "city": "Addis Ababa"},
    "admin": {"username": "admin", "password": "passwordadmin"},
    "telebirr": {
        # mode: "test"  -> heuristic + OCR verification (no external calls)
        #        "live"  -> also queries the Telebirr merchant API (requires credentials)
        "mode": "test",
        "app_id": "",
        "merchant_id": "",
        "secret_key": "",
        "api_url": "https://api.ethiotelebirr.et/api/merchantpayment/v1",
    },
    "working_hours": {"start": "09:00", "end": "19:00", "slot_minutes": 60},
    "stylist_password_default": "1234",
}

# --------------------------------------------------------------------------- utils

def load_config():
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text())
            for key, val in DEFAULT_CONFIG.items():
                cfg.setdefault(key, val)
            return cfg
        except Exception:
            pass
    CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2))
    return json.loads(json.dumps(DEFAULT_CONFIG))


CONFIG = load_config()

PBKDF2_ITERATIONS = 120_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


BOOKING_HOLD_MINUTES = 10  # unpaid awaiting_receipt bookings release their slot after this


def now_iso():
    return dt.datetime.now().isoformat(timespec="seconds")


def hold_cutoff_iso():
    return (dt.datetime.now() - dt.timedelta(minutes=BOOKING_HOLD_MINUTES)).isoformat(timespec="seconds")


def today_str():
    return dt.date.today().isoformat()


# --------------------------------------------------------------------------- schema

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tiers (
  id INTEGER PRIMARY KEY,
  name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS services (
  id INTEGER PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  duration_min INTEGER NOT NULL DEFAULT 60
);
CREATE TABLE IF NOT EXISTS prices (
  tier_id INTEGER NOT NULL REFERENCES tiers(id),
  service_id INTEGER NOT NULL REFERENCES services(id),
  amount INTEGER NOT NULL,
  PRIMARY KEY (tier_id, service_id)
);
CREATE TABLE IF NOT EXISTS stylists (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  username TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  tier_id INTEGER REFERENCES tiers(id),
  phone TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  bio TEXT NOT NULL DEFAULT '',
  specialty TEXT NOT NULL DEFAULT '',
  photo TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS customers (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  phone TEXT UNIQUE NOT NULL,
  email TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
  id INTEGER PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers(id),
  stylist_id INTEGER NOT NULL REFERENCES stylists(id),
  tier_id INTEGER NOT NULL REFERENCES tiers(id),
  date TEXT NOT NULL,
  time TEXT NOT NULL,
  duration_min INTEGER NOT NULL DEFAULT 60,
  total INTEGER NOT NULL,
  status TEXT NOT NULL,
  ref TEXT UNIQUE NOT NULL,
  notes TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS booking_items (
  booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
  service_id INTEGER NOT NULL REFERENCES services(id),
  amount INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY,
  booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
  amount INTEGER NOT NULL,
  trx_id TEXT NOT NULL,
  payer_phone TEXT,
  receipt_path TEXT,
  ocr_text TEXT,
  verdict TEXT,
  checks TEXT,
  status TEXT NOT NULL,
  note TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_trx ON payments(trx_id);
CREATE TABLE IF NOT EXISTS blocked_trx (
  trx_id TEXT PRIMARY KEY,
  reason TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attendance (
  id INTEGER PRIMARY KEY,
  stylist_id INTEGER NOT NULL REFERENCES stylists(id),
  date TEXT NOT NULL,
  check_in TEXT,
  check_out TEXT,
  method TEXT,
  UNIQUE (stylist_id, date)
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_type TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  expires REAL NOT NULL
);
"""

SEED_TIERS = ["STYLIST", "SENIOR STYLIST", "CREATIVE DIRECTOR"]
SEED_SERVICES = [
    ("Cut & Blowout", 60),
    ("Silk Press", 75),
    ("Gloss Treatment", 45),
    ("Bang Trim", 20),
    ("Scalp Ritual", 40),
]
# tier -> service -> price (matches the printed receipts on the landing page)
SEED_PRICES = {
    "STYLIST": {"Cut & Blowout": 85, "Silk Press": 75, "Gloss Treatment": 55, "Bang Trim": 25, "Scalp Ritual": 45},
    "SENIOR STYLIST": {"Cut & Blowout": 105, "Silk Press": 90, "Gloss Treatment": 65, "Bang Trim": 30, "Scalp Ritual": 55},
    "CREATIVE DIRECTOR": {"Cut & Blowout": 130, "Silk Press": 110, "Gloss Treatment": 75, "Bang Trim": 35, "Scalp Ritual": 65},
}
SEED_STYLISTS = [
    ("a", "a", "STYLIST", "+251911223344"),
    ("b", "b", "SENIOR STYLIST", "+251922334455"),
    ("c", "c", "CREATIVE DIRECTOR", "+251933445566"),
]


def init_db():
    DATA.mkdir(exist_ok=True)
    RECEIPTS.mkdir(exist_ok=True)
    fresh = not DB_PATH.exists()
    conn = db()
    conn.executescript(SCHEMA)
    # migrate existing databases with profile columns
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(stylists)")}
    for col, decl in (("bio", "TEXT NOT NULL DEFAULT ''"),
                      ("specialty", "TEXT NOT NULL DEFAULT ''"),
                      ("photo", "TEXT NOT NULL DEFAULT ''")):
        if col not in cols:
            conn.execute(f"ALTER TABLE stylists ADD COLUMN {col} {decl}")

    def one(sql, args=()):
        return conn.execute(sql, args).fetchone()

    if not one("SELECT value FROM settings WHERE key='hmac_secret'"):
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('hmac_secret',?)", (secrets.token_hex(32),))
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('created_at',?)", (now_iso(),))

    for name in SEED_TIERS:
        conn.execute("INSERT OR IGNORE INTO tiers(name) VALUES(?)", (name,))
    for name, dur in SEED_SERVICES:
        conn.execute("INSERT OR IGNORE INTO services(name,duration_min) VALUES(?,?)", (name, dur))

    tier_ids = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM tiers")}
    svc_ids = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM services")}
    for tier, items in SEED_PRICES.items():
        for svc, amount in items.items():
            conn.execute(
                "INSERT OR IGNORE INTO prices(tier_id,service_id,amount) VALUES(?,?,?)",
                (tier_ids[tier], svc_ids[svc], amount),
            )

    # admins table
    conn.execute("""CREATE TABLE IF NOT EXISTS admins (
      id INTEGER PRIMARY KEY,
      username TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL,
      created_at TEXT NOT NULL)""")
    if not one("SELECT id FROM admins LIMIT 1"):
        conn.execute(
            "INSERT INTO admins(username,password_hash,created_at) VALUES(?,?,?)",
            (CONFIG["admin"]["username"], hash_password(CONFIG["admin"]["password"]), now_iso()),
        )

    default_pw = CONFIG.get("stylist_password_default", "1234")
    for name, username, tier, phone in SEED_STYLISTS:
        if not one("SELECT id FROM stylists WHERE username=?", (username,)):
            conn.execute(
                "INSERT INTO stylists(name,username,password_hash,tier_id,phone,active,created_at) VALUES(?,?,?,?,?,1,?)",
                (name, username, hash_password(default_pw), tier_ids[tier], phone, now_iso()),
            )
    conn.commit()
    conn.close()
    return fresh


# --------------------------------------------------------------------------- auth

SESSION_COOKIE = "hl_session"
SESSION_TTL = 7 * 24 * 3600


def create_session(user_type: str, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    conn = db()
    conn.execute("INSERT INTO sessions(token,user_type,user_id,expires) VALUES(?,?,?,?)",
                 (token, user_type, user_id, time.time() + SESSION_TTL))
    conn.commit()
    conn.close()
    return token


def get_session(token):
    if not token:
        return None
    conn = db()
    row = conn.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
    conn.close()
    if not row or row["expires"] < time.time():
        return None
    return {"user_type": row["user_type"], "user_id": row["user_id"]}


def destroy_session(token):
    conn = db()
    conn.execute("DELETE FROM sessions WHERE token=?", (token,))
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- domain helpers

def get_setting(key, default=None):
    conn = db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def att_sig(stylist_id: int, date: str) -> str:
    secret = get_setting("hmac_secret", "dev")
    return hmac.new(secret.encode(), f"att|{stylist_id}|{date}".encode(), hashlib.sha256).hexdigest()[:8].upper()


def attendance_code(stylist_id: int, date: str = None) -> str:
    date = date or today_str()
    return f"HARLOW|ATT|{stylist_id}|{date}|{att_sig(stylist_id, date)}"


def parse_attendance_code(code: str):
    code = (code or "").strip()
    m = re.match(r"^HARLOW\|ATT\|(\d+)\|(\d{4}-\d{2}-\d{2})\|([0-9A-Fa-f]{8})$", code)
    if not m:
        return None, None, "Malformed code"
    sid, date, sig = int(m.group(1)), m.group(2), m.group(3).upper()
    if date != today_str():
        return None, None, f"Code is for {date}, not today"
    if not hmac.compare_digest(sig, att_sig(sid, date)):
        return None, None, "Invalid signature"
    return sid, date, None


def cust_sig(booking_id: int, ref: str) -> str:
    secret = get_setting("hmac_secret", "dev")
    return hmac.new(secret.encode(), f"cust|{booking_id}|{ref}".encode(), hashlib.sha256).hexdigest()[:8].upper()


def customer_pass_code(booking_id: int, ref: str) -> str:
    """Signed QR payload carried by the customer's booking pass."""
    return f"HARLOW|CUST|{booking_id}|{ref}|{cust_sig(booking_id, ref)}"


def parse_customer_pass(code: str):
    code = (code or "").strip()
    m = re.match(r"^HARLOW\|CUST\|(\d+)\|([A-Za-z0-9-]+)\|([0-9A-Fa-f]{8})$", code)
    if not m:
        return None, "Not a valid Harlow customer pass"
    bid, ref, sig = int(m.group(1)), m.group(2), m.group(3).upper()
    conn = db()
    row = conn.execute("SELECT ref FROM bookings WHERE id=?", (bid,)).fetchone()
    conn.close()
    if not row or row["ref"] != ref:
        return None, "Booking not found"
    if not hmac.compare_digest(sig, cust_sig(bid, ref)):
        return None, "Invalid pass signature"
    return bid, None


def clean_photo(value):
    """Accept only a small base64 image data URL for a profile photo."""
    value = (value or "").strip()
    if not value:
        return ""
    if not re.match(r"^data:image/(png|jpeg|jpg|webp);base64,[A-Za-z0-9+/=]+$", value):
        raise ValueError("Photo must be a PNG, JPEG or WebP image")
    if len(value) > 2_500_000:
        raise ValueError("Photo is too large")
    return value


def stylist_profile(conn, stylist_id):
    row = conn.execute(
        "SELECT s.id,s.name,s.username,s.phone,s.active,s.created_at,"
        "s.bio,s.specialty,s.photo,s.tier_id,t.name AS tier "
        "FROM stylists s LEFT JOIN tiers t ON t.id=s.tier_id WHERE s.id=?",
        (stylist_id,)).fetchone()
    if not row:
        return None
    profile = dict(row)
    stats = conn.execute(
        "SELECT COUNT(*) AS bookings, "
        "SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed, "
        "COALESCE(SUM(CASE WHEN status IN ('confirmed','completed') THEN total ELSE 0 END),0) AS revenue "
        "FROM bookings WHERE stylist_id=?", (stylist_id,)).fetchone()
    att = conn.execute(
        "SELECT COUNT(*) AS days, COALESCE(SUM(check_in IS NOT NULL),0) AS checked_in "
        "FROM attendance WHERE stylist_id=? AND date >= date('now','start of month')",
        (stylist_id,)).fetchone()
    hours = 0.0
    for r in conn.execute(
            "SELECT check_in,check_out FROM attendance WHERE stylist_id=? "
            "AND date >= date('now','start of month')", (stylist_id,)):
        h = _shift_hours(r["check_in"], r["check_out"])
        if h is not None:
            hours += h
    profile["stats"] = {
        "bookings": stats["bookings"] or 0,
        "completed": stats["completed"] or 0,
        "revenue": stats["revenue"] or 0,
        "days_present": att["checked_in"] or 0,
        "hours": round(hours, 1),
    }
    return profile


def parse_month(month: str):
    """Return (first day of month, number of days) for YYYY-MM, defaulting to current month."""
    try:
        year, mon = map(int, (month or "").split("-"))
        first = dt.date(year, mon, 1)
    except (ValueError, AttributeError):
        first = dt.date.today().replace(day=1)
    next_month = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return first, (next_month - first).days


def _shift_hours(check_in, check_out):
    try:
        a = dt.datetime.strptime(check_in, "%H:%M")
        b = dt.datetime.strptime(check_out, "%H:%M")
        return max(0.0, (b - a).total_seconds() / 3600)
    except (TypeError, ValueError):
        return None


def attendance_calendar_month(stylist_id, month: str):
    first, ndays = parse_month(month)
    last = first + dt.timedelta(days=ndays - 1)
    conn = db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM attendance WHERE stylist_id=? AND date BETWEEN ? AND ? ORDER BY date",
        (stylist_id, first.isoformat(), last.isoformat()))]
    conn.close()
    hours = sum(h for r in rows if (h := _shift_hours(r["check_in"], r["check_out"])) is not None)
    return {
        "month": first.strftime("%Y-%m"), "days_in_month": ndays,
        "offset": first.weekday(),  # Monday-first calendar
        "today": today_str(),
        "records": rows, "cells": {r["date"]: r for r in rows if r["check_in"]},
        "present": sum(1 for r in rows if r["check_in"]), "hours": round(hours, 1),
    }


def attendance_summary(days: int = 14):
    """Aggregated, graphical-ready attendance data for the last `days` days."""
    days = max(7, min(int(days), 31))
    today = dt.date.today()
    start = today - dt.timedelta(days=days - 1)
    conn = db()
    stylists = [dict(r) for r in conn.execute(
        "SELECT s.id,s.name,t.name AS tier FROM stylists s LEFT JOIN tiers t ON t.id=s.tier_id "
        "WHERE s.active=1 ORDER BY s.id")]
    rows = [dict(r) for r in conn.execute(
        "SELECT a.stylist_id,a.date,a.check_in,a.check_out,a.method,s.name "
        "FROM attendance a JOIN stylists s ON s.id=a.stylist_id "
        "WHERE a.date>=? AND a.date<=? ORDER BY a.date",
        (start.isoformat(), today.isoformat()))]
    conn.close()

    active_ids = {s["id"] for s in stylists}
    cells = {}
    for r in rows:
        if r["stylist_id"] in active_ids:
            cells.setdefault(r["date"], {})[str(r["stylist_id"])] = {
                "check_in": r["check_in"], "check_out": r["check_out"],
                "method": r["method"], "name": r["name"],
            }

    def to_minutes(hhmm):
        try:
            h, m = map(int, (hhmm or "").split(":"))
            return h * 60 + m
        except (ValueError, AttributeError):
            return None

    def hours_of(cell):
        a, b = to_minutes(cell["check_in"]), to_minutes(cell["check_out"])
        return (b - a) / 60 if a is not None and b is not None and b > a else None

    dates = [(start + dt.timedelta(days=i)).isoformat() for i in range(days)]
    daily = []
    for date in dates:
        present = len(cells.get(date, {}))
        total = len(stylists)
        daily.append({
            "date": date,
            "present": present,
            "absent": max(0, total - present),
            "total": total,
            "rate": round(present / total * 100) if total else 0,
        })

    per_stylist = []
    all_hours = []
    checkins = []
    for s in stylists:
        days_present = 0
        shours = []
        for date in dates:
            cell = cells.get(date, {}).get(str(s["id"]))
            if cell:
                days_present += 1
                h = hours_of(cell)
                if h is not None:
                    shours.append(h)
                    all_hours.append(h)
                ci = to_minutes(cell["check_in"])
                if ci is not None:
                    checkins.append(ci)
        total_h = sum(shours)
        per_stylist.append({
            "id": s["id"], "name": s["name"], "tier": s["tier"],
            "days_present": days_present, "days": days,
            "rate": round(days_present / days * 100) if days else 0,
            "hours": round(total_h, 1),
            "avg_hours": round(total_h / len(shours), 1) if shours else 0,
        })

    today_cells = cells.get(today.isoformat(), {})
    now_hhmm = dt.datetime.now().strftime("%H:%M")
    roster = []
    for s in stylists:
        cell = today_cells.get(str(s["id"]))
        if not cell:
            state = "absent"
        elif cell["check_out"]:
            state = "out"
        else:
            state = "in"
        roster.append({
            "id": s["id"], "name": s["name"], "tier": s["tier"], "state": state,
            "check_in": cell["check_in"] if cell else None,
            "check_out": cell["check_out"] if cell else None,
            "method": cell["method"] if cell else None,
        })

    avg_ci = round(sum(checkins) / len(checkins)) if checkins else None
    avg_checkin = f"{avg_ci // 60:02d}:{avg_ci % 60:02d}" if avg_ci is not None else "—"
    return {
        "days": days, "today": today.isoformat(),
        "daily": daily, "stylists": per_stylist, "roster": roster, "cells": cells,
        "total_hours": round(sum(all_hours), 1),
        "avg_checkin": avg_checkin,
        "present_today": len(today_cells),
        "total_stylists": len(stylists),
        "rate": round(len(today_cells) / len(stylists) * 100) if stylists else 0,
        "period_rate": round(sum(x["days_present"] for x in per_stylist) / (len(stylists) * days) * 100)
        if stylists and days else 0,
        "now": now_hhmm,
    }


def compute_total(tier_id: int, service_ids) -> int:
    conn = db()
    total = 0
    for sid in service_ids:
        row = conn.execute("SELECT amount FROM prices WHERE tier_id=? AND service_id=?", (tier_id, sid)).fetchone()
        if not row:
            conn.close()
            return None
        total += row["amount"]
    conn.close()
    return total


def available_slots(date: str, stylist_id, duration_min: int = 60, tier_id=None):
    """Return open HH:MM slots for the requested service duration and tier."""
    wh = CONFIG["working_hours"]
    start_h, start_m = map(int, wh["start"].split(":"))
    end_h, end_m = map(int, wh["end"].split(":"))
    step = int(wh.get("slot_minutes", 60))
    duration_min = max(1, int(duration_min))
    conn = db()
    if stylist_id == "any" or stylist_id is None:
        if tier_id is None:
            stylists = [r["id"] for r in conn.execute("SELECT id FROM stylists WHERE active=1")]
        else:
            stylists = [r["id"] for r in conn.execute(
                "SELECT id FROM stylists WHERE active=1 AND tier_id=?", (int(tier_id),))]
    else:
        if tier_id is None:
            stylists = [r["id"] for r in conn.execute(
                "SELECT id FROM stylists WHERE id=? AND active=1", (int(stylist_id),))]
        else:
            stylists = [r["id"] for r in conn.execute(
                "SELECT id FROM stylists WHERE id=? AND active=1 AND tier_id=?",
                (int(stylist_id), int(tier_id)))]
    cutoff = hold_cutoff_iso()
    busy = {}
    for sid in stylists:
        rows = conn.execute(
            "SELECT time,duration_min FROM bookings WHERE stylist_id=? AND date=? "
            "AND status NOT IN ('cancelled','rejected') "
            "AND NOT (status='awaiting_receipt' AND created_at < ?)",
            (sid, date, cutoff),
        ).fetchall()
        busy[sid] = [(r["time"], r["duration_min"]) for r in rows]
    conn.close()

    slots = []
    cur = dt.datetime(2000, 1, 1, start_h, start_m)
    end = dt.datetime(2000, 1, 1, end_h, end_m)
    while cur + dt.timedelta(minutes=duration_min) <= end:
        t = cur.strftime("%H:%M")
        if stylist_id == "any" or stylist_id is None:
            free = any(
                not any(_overlaps(t, duration_min, bt, bd) for bt, bd in busy[s])
                for s in stylists
            )
        else:
            free = bool(stylists) and not any(
                _overlaps(t, duration_min, bt, bd) for bt, bd in busy[stylists[0]])
        if free and (date > today_str() or t >= dt.datetime.now().strftime("%H:%M")):
            slots.append(t)
        cur += dt.timedelta(minutes=step)
    return slots


def _overlaps(a_start, a_dur, b_start, b_dur):
    a0 = dt.datetime.strptime(a_start, "%H:%M")
    b0 = dt.datetime.strptime(b_start, "%H:%M")
    a1 = a0 + dt.timedelta(minutes=a_dur)
    b1 = b0 + dt.timedelta(minutes=b_dur)
    return a0 < b1 and b0 < a1


# --------------------------------------------------------------------------- receipt verification

def ocr_image(path: Path) -> str:
    if not shutil.which("tesseract") or not path.exists():
        return ""
    try:
        proc = subprocess.run(
            ["tesseract", str(path), "-", "--psm", "6"],
            capture_output=True, text=True, timeout=40,
        )
        return proc.stdout or ""
    except Exception:
        return ""


def query_telebirr(trx_id: str, amount: int):
    """Live Telebirr merchant query. Returns dict(ok, detail) or None if not configured."""
    t = CONFIG.get("telebirr", {})
    if t.get("mode") != "live" or not all(t.get(k) for k in ("app_id", "merchant_id", "secret_key")):
        return None
    try:
        import urllib.request
        payload = json.dumps({
            "appId": t["app_id"], "merchantId": t["merchant_id"],
            "trxId": trx_id, "amount": amount,
        }).encode()
        req = urllib.request.Request(
            t["api_url"].rstrip("/") + "/transaction/query",
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": t["secret_key"]},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode())
        ok = str(data.get("status", "")).lower() in ("success", "completed", "0")
        return {"ok": ok, "detail": json.dumps(data)[:500]}
    except Exception as exc:  # network / credential problems -> treat as inconclusive
        return {"ok": False, "detail": f"API error: {exc}"}


def verify_receipt(booking, trx_id: str, payer_phone: str, receipt_path: Path, ocr: str):
    """
    Decide whether an attached Telebirr receipt is real or fake.
    Returns (verdict, checks, note) where verdict in {verified, review, fake}.
    """
    checks = []
    digits = re.sub(r"\D", "", trx_id or "")
    amount = booking["total"]

    def add(name, ok, detail, hard=True):
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "hard": bool(hard)})

    # 1. image attached
    has_image = bool(receipt_path) and receipt_path.exists() and receipt_path.stat().st_size > 2048
    add("Receipt image attached", has_image, "image present" if has_image else "no image uploaded", hard=True)
    if not has_image:
        return "fake", checks, "No receipt image attached"

    # 2. transaction id format (Telebirr TrxIds are long numeric strings)
    fmt_ok = len(digits) >= 10
    add("Transaction ID format", fmt_ok, f"{len(digits)} digits", hard=True)
    if not fmt_ok:
        return "fake", checks, "Transaction ID is not a valid Telebirr reference"

    # 3. never reused
    conn = db()
    dup = conn.execute("SELECT id,status FROM payments WHERE trx_id=?", (trx_id,)).fetchone()
    blocked = conn.execute("SELECT reason FROM blocked_trx WHERE trx_id=?", (trx_id,)).fetchone()
    conn.close()
    add("Transaction not already used", dup is None,
        "unique" if dup is None else f"already used (payment #{dup['id']}, {dup['status']})", hard=True)
    add("Transaction not blacklisted", blocked is None,
        "clean" if blocked is None else (blocked["reason"] or "blocked"), hard=True)
    if dup or blocked:
        return "fake", checks, "This transaction ID has already been used"

    # 4. OCR forensics: missing/unreadable OCR requires review; clear mismatches are rejected.
    ocr_clean = re.sub(r"\s+", " ", ocr).strip()
    runs = re.findall(r"\d{8,}", ocr_clean)
    if runs:
        trx_match = any(digits == r for r in runs)
        add("Receipt shows the same transaction ID", trx_match,
            "match" if trx_match else f"image shows {runs[:3]}", hard=True)
        if not trx_match:
            return "fake", checks, "Receipt image shows a different transaction ID"
    else:
        add("Receipt shows the same transaction ID", False,
            "transaction ID could not be read from the receipt", hard=False)

    amount_text = str(amount)
    amount_variants = {amount_text, f"{amount_text}.00", f"{amount:,}", f"{amount:,.2f}"}
    amount_seen = any(re.search(rf"(?<!\d){re.escape(token)}(?!\d)", ocr_clean)
                      for token in amount_variants)
    currency_amounts = re.findall(
        r"(?:ETB|BIRR|AMOUNT|TOTAL)\s*[:：]?\s*([\d,]+(?:\.\d{2})?)|"
        r"([\d,]+(?:\.\d{2})?)\s*(?:ETB|BIRR)", ocr_clean, re.I)
    parsed_amounts = []
    for left, right in currency_amounts:
        token = (left or right).replace(",", "")
        try:
            parsed_amounts.append(int(float(token)))
        except ValueError:
            pass
    if parsed_amounts and amount not in parsed_amounts:
        add("Amount matches booking", False,
            f"receipt shows {parsed_amounts}; expected ETB {amount}", hard=True)
        return "fake", checks, "Receipt amount does not match the booking total"
    amount_ok = amount_seen or amount in parsed_amounts
    add("Amount matches booking", amount_ok,
        f"ETB {amount} found" if amount_ok else f"ETB {amount} could not be read", hard=amount_ok)

    brand_seen = bool(re.search(r"tele\s*birr|telebirr|teletebirr|ቴሌብር|trx\s*id|transaction", ocr_clean, re.I))
    add("Telebirr branding detected", brand_seen, "found" if brand_seen else "not detected", hard=False)

    # 6. optional live API confirmation
    api = query_telebirr(trx_id, amount)
    if api is not None:
        add("Telebirr API confirmation", api["ok"], api["detail"], hard=True)
        if not api["ok"]:
            return "fake", checks, "Telebirr API could not confirm this transaction"

    hard_fails = [c for c in checks if c["hard"] and not c["ok"]]
    soft_fails = [c for c in checks if not c["hard"] and not c["ok"]]
    if hard_fails:
        return "fake", checks, hard_fails[0]["detail"]
    if soft_fails:
        return "review", checks, "Automated checks passed partially — needs admin review"
    if api is None:
        add("Live Telebirr settlement confirmation", False,
            "not configured; visible receipt checks cannot prove funds were received", hard=False)
        return "review", checks, "Receipt details match, but settlement is unconfirmed; admin review is required"
    return "verified", checks, "Telebirr confirmed the transaction and all receipt checks passed"


# --------------------------------------------------------------------------- HTTP handler

class Handler(BaseHTTPRequestHandler):
    server_version = "HarlowSalon/1.0"
    protocol_version = "HTTP/1.1"

    # ---------------- plumbing ----------------
    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else "") or "404" in (fmt % args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _cookies(self):
        out = {}
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _cors(self):
        origin = self.headers.get("Origin")
        if not origin:
            return
        host = (self.headers.get("Host") or "").split(":")[0]
        allowed = origin == "null" or any(
            origin.startswith(prefix) for prefix in
            ("http://127.0.0.1:", "http://localhost:", "http://[::1]:")
        ) or (
            origin.startswith("http://") and bool(host)
            and urlparse(origin).hostname == host
        )
        if allowed:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Vary", "Origin")

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, body: bytes, ctype: str, status=200, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'inline; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _html_file(self, path: Path, status=200):
        data = path.read_bytes()
        # Clean routes like /customer serve customer/index.html from /, so relative assets
        # need a base pointing at /web/ (while /web/*.js and /web/*.css stay unchanged).
        route = urlparse(self.path).path
        if path.parent == WEB and "/" not in route.lstrip("/"):
            data = data.replace(b"<head>", b'<head><base href="/web/">', 1)
        self._bytes(data, "text/html; charset=utf-8", status)

    def _error(self, msg, status=400):
        self._json({"error": msg}, status)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode() or "{}")
        except Exception:
            return {}

    def _set_session_cookie(self, token, cross_site=False):
        samesite = "SameSite=None; Secure" if cross_site else "SameSite=Lax"
        self.send_header("Set-Cookie", f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; {samesite}; Max-Age={SESSION_TTL}")

    def _session(self):
        return get_session(self._cookies().get(SESSION_COOKIE))

    def _require(self, role):
        sess = self._session()
        if not sess or sess["user_type"] != role:
            return None
        conn = db()
        if role == "admin":
            row = conn.execute("SELECT id,username FROM admins WHERE id=?", (sess["user_id"],)).fetchone()
        else:
            row = conn.execute(
                "SELECT id,name,username,tier_id,active,phone,bio,specialty,photo "
                "FROM stylists WHERE id=?", (sess["user_id"],)).fetchone()
        conn.close()
        if not row or (role == "stylist" and not row["active"]):
            return None
        return dict(row)

    # ---------------- static ----------------
    def _serve_static(self, url_path: str) -> bool:
        rel = url_path.lstrip("/")
        if not rel:
            rel = "index.html"
        target = (ROOT / rel).resolve()
        if not str(target).startswith(str(ROOT.resolve())):
            return False
        if target.is_dir():
            target = target / "index.html"
        if not target.exists() or not target.is_file():
            return False
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix in (".js",):
            ctype = "text/javascript; charset=utf-8"
        elif target.suffix in (".css",):
            ctype = "text/css; charset=utf-8"
        self._bytes(target.read_bytes(), ctype)
        return True

    # ---------------- routing ----------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        routes = {
            "/customer": lambda: self._html_file(ROOT / "customer" / "index.html"),
            "/stylist": lambda: self._html_file(ROOT / "stylist" / "index.html"),
            "/admin": lambda: self._html_file(ROOT / "admin" / "index.html"),
            "/stylist-login": lambda: self._html_file(ROOT / "stylist" / "stylist-login.html"),
            "/admin-login": lambda: self._html_file(ROOT / "admin" / "admin-login.html"),
        }
        if path in routes:
            try:
                return routes[path]()
            except FileNotFoundError:
                return self._error("page missing", 404)

        if path.startswith("/api/"):
            return self._api_get(path, qs)
        if not self._serve_static(path):
            self._error("not found", 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/"):
            return self._api_post(path)
        self._error("not found", 404)

    def do_OPTIONS(self):
        if urlparse(self.path).path.startswith("/api/"):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()
        else:
            self._error("not found", 404)

    # ---------------- API: writes ----------------
    def _api_post(self, path):
        body = self._body()

        if path == "/api/bookings":
            return self._create_booking(body)
        if path == "/api/payments":
            return self._create_payment(body)
        if path == "/api/auth/login":
            return self._login(body)

        sess = self._session()
        if path == "/api/auth/logout":
            destroy_session(self._cookies().get(SESSION_COOKIE, ""))
            self.send_response(204)
            self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0")
            self.send_header("Content-Length", "0")
            self._cors()
            self.end_headers()
            return

        # stylist endpoints
        if path.startswith("/api/stylist/"):
            stylist = self._require("stylist")
            if not stylist:
                return self._error("unauthorized", 401)
            return self._stylist_post(path, body, stylist)

        # admin endpoints
        if path.startswith("/api/admin/"):
            admin = self._require("admin")
            if not admin:
                return self._error("unauthorized", 401)
            return self._admin_post(path, body, admin)

        return self._error("not found", 404)

    # ---------------- booking ----------------
    def _create_booking(self, body):
        try:
            name = (body.get("name") or "").strip()
            phone = re.sub(r"\D", "", body.get("phone") or "")
            email = (body.get("email") or "").strip() or None
            date = body.get("date")
            time_ = body.get("time")
            tier_id = int(body.get("tier_id"))
            service_ids = [int(x) for x in (body.get("service_ids") or [])]
            stylist_choice = body.get("stylist_id", "any")
        except Exception:
            return self._error("Invalid request")

        if not name or len(phone) < 9:
            return self._error("Name and a valid phone number are required")
        try:
            booking_date = dt.date.fromisoformat(date or "")
        except ValueError:
            return self._error("Invalid date")
        if booking_date < dt.date.today():
            return self._error("Choose a date that has not passed")
        if not time_ or not re.match(r"^\d{2}:\d{2}$", time_):
            return self._error("Invalid time")
        try:
            dt.datetime.strptime(time_, "%H:%M")
        except ValueError:
            return self._error("Invalid time")
        if not service_ids or len(service_ids) != len(set(service_ids)):
            return self._error("Choose one or more different services")

        conn = db()
        conn.execute("BEGIN IMMEDIATE")
        tier = conn.execute("SELECT id,name FROM tiers WHERE id=?", (tier_id,)).fetchone()
        if not tier:
            conn.close()
            return self._error("Unknown tier")

        total = compute_total(tier_id, service_ids)
        if total is None:
            conn.close()
            return self._error("Unknown service")

        duration = conn.execute(
            "SELECT COALESCE(SUM(duration_min),60) AS d FROM services WHERE id IN (%s)"
            % ",".join("?" * len(service_ids)), service_ids).fetchone()["d"] or 60

        # Avoid burning extra slots when the same customer re-submits or double-clicks.
        existing = conn.execute(
            "SELECT b.*, c.phone, s.name AS stylist FROM bookings b "
            "JOIN customers c ON c.id=b.customer_id JOIN stylists s ON s.id=b.stylist_id "
            "WHERE c.phone=? AND b.date=? AND b.time=? AND b.tier_id=? "
            "AND b.status IN ('awaiting_receipt','review','confirmed') "
            "AND NOT (b.status='awaiting_receipt' AND b.created_at < ?) "
            "ORDER BY b.id DESC LIMIT 1",
            (phone, date, time_, tier_id, hold_cutoff_iso())).fetchone()
        if existing:
            items = {r["service_id"] for r in conn.execute(
                "SELECT service_id FROM booking_items WHERE booking_id=?", (existing["id"],)).fetchall()}
            if items == set(service_ids):
                conn.close()
                return self._json({
                    "booking_id": existing["id"], "ref": existing["ref"], "amount": existing["total"],
                    "date": existing["date"], "time": existing["time"], "stylist": existing["stylist"],
                    "tier": tier["name"], "status": existing["status"], "merchant": CONFIG["merchant"],
                    "pass": customer_pass_code(existing["id"], existing["ref"]),
                })

        # The submitted slot must still be open for the entire requested service duration.
        try:
            availability_stylist = "any" if stylist_choice in ("any", "", None) else int(stylist_choice)
            if time_ not in available_slots(date, availability_stylist, duration, tier_id):
                conn.close()
                return self._error("That time is outside working hours or no longer available")
        except (TypeError, ValueError):
            conn.close()
            return self._error("Stylist unavailable")

        # Assign to an active stylist in the selected tier, checking the full service duration.
        if stylist_choice in ("any", "", None):
            candidates = [dict(r) for r in conn.execute(
                "SELECT id,name FROM stylists WHERE active=1 AND tier_id=? ORDER BY id", (tier_id,))]
        else:
            try:
                chosen_id = int(stylist_choice)
            except (TypeError, ValueError):
                conn.close()
                return self._error("Stylist unavailable")
            row = conn.execute(
                "SELECT id,name FROM stylists WHERE id=? AND active=1 AND tier_id=?",
                (chosen_id, tier_id)).fetchone()
            if not row:
                conn.close()
                return self._error("Choose an active stylist in the selected tier")
            candidates = [dict(row)]

        chosen = None
        for cand in candidates:
            busy = conn.execute(
                "SELECT time,duration_min FROM bookings WHERE stylist_id=? AND date=? "
                "AND status NOT IN ('cancelled','rejected') "
                "AND NOT (status='awaiting_receipt' AND created_at < ?)",
                (cand["id"], date, hold_cutoff_iso())).fetchall()
            if not any(_overlaps(time_, duration, b["time"], b["duration_min"]) for b in busy):
                chosen = cand
                break
        if not chosen:
            conn.close()
            return self._error("That time is no longer available — pick another slot")

        # customer upsert
        cust = conn.execute("SELECT id FROM customers WHERE phone=?", (phone,)).fetchone()
        if cust:
            customer_id = cust["id"]
            conn.execute("UPDATE customers SET name=?, email=? WHERE id=?", (name, email, customer_id))
        else:
            cur = conn.execute("INSERT INTO customers(name,phone,email,created_at) VALUES(?,?,?,?)",
                               (name, phone, email, now_iso()))
            customer_id = cur.lastrowid

        cur = conn.execute(
            "INSERT INTO bookings(customer_id,stylist_id,tier_id,date,time,duration_min,total,status,ref,notes,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (customer_id, chosen["id"], tier_id, date, time_, duration, total,
             "awaiting_receipt", "", body.get("notes") or "", now_iso()),
        )
        booking_id = cur.lastrowid
        ref = f"HRL-{date.replace('-', '')}-{booking_id:04d}"
        conn.execute("UPDATE bookings SET ref=? WHERE id=?", (ref, booking_id))
        for sid in service_ids:
            amount = conn.execute("SELECT amount FROM prices WHERE tier_id=? AND service_id=?",
                                  (tier_id, sid)).fetchone()["amount"]
            conn.execute("INSERT INTO booking_items(booking_id,service_id,amount) VALUES(?,?,?)",
                         (booking_id, sid, amount))
        conn.commit()
        conn.close()
        return self._json({
            "booking_id": booking_id, "ref": ref, "amount": total, "date": date, "time": time_,
            "stylist": chosen["name"], "tier": tier["name"], "status": "awaiting_receipt",
            "merchant": CONFIG["merchant"],
            "pass": customer_pass_code(booking_id, ref),
        })

    # ---------------- payment ----------------
    def _create_payment(self, body):
        try:
            booking_id = int(body.get("booking_id"))
            trx_id = re.sub(r"\D", "", (body.get("trx_id") or "").strip())
            payer_phone = re.sub(r"\D", "", body.get("payer_phone") or "")
            image = body.get("image") or ""
        except Exception:
            return self._error("Invalid request")

        conn = db()
        booking = conn.execute(
            "SELECT b.*, c.phone AS customer_phone FROM bookings b "
            "JOIN customers c ON c.id=b.customer_id WHERE b.id=?", (booking_id,)).fetchone()
        if not booking:
            conn.close()
            return self._error("Booking not found", 404)
        if booking["status"] not in ("awaiting_receipt", "review"):
            conn.close()
            return self._error(f"Booking is already {booking['status']}")
        if not trx_id or not payer_phone:
            conn.close()
            return self._error("Transaction ID and payer phone are required")

        receipt_path = None
        if image:
            m = re.match(r"^data:image/(png|jpe?g|webp);base64,(.+)$", image, re.S)
            if not m:
                conn.close()
                return self._error("Receipt must be a PNG/JPEG/WebP image")
            ext = {"jpg": "jpg", "jpeg": "jpg", "png": "png", "webp": "webp"}[m.group(1)]
            if len(m.group(2)) > 12 * 1024 * 1024:
                conn.close()
                return self._error("Image too large (max 8 MB)")
            try:
                raw = base64.b64decode(m.group(2), validate=True)
            except (ValueError, base64.binascii.Error):
                conn.close()
                return self._error("Receipt image is not valid base64")
            if len(raw) > 8 * 1024 * 1024:
                conn.close()
                return self._error("Image too large (max 8 MB)")
            valid_image = (
                (ext == "png" and raw.startswith(b"\x89PNG\r\n\x1a\n"))
                or (ext == "jpg" and raw.startswith(b"\xff\xd8\xff"))
                or (ext == "webp" and len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
            )
            if not valid_image:
                conn.close()
                return self._error("Image contents do not match the selected image type")
            receipt_path = RECEIPTS / f"booking{booking_id}_{int(time.time())}.{ext}"
            receipt_path.write_bytes(raw)

        ocr = ocr_image(receipt_path) if receipt_path else ""
        verdict, checks, note = verify_receipt(booking, trx_id, payer_phone, receipt_path, ocr)

        status = {"verified": "verified", "review": "pending", "fake": "rejected"}[verdict]
        try:
            conn.execute(
                "INSERT INTO payments(booking_id,amount,trx_id,payer_phone,receipt_path,ocr_text,verdict,checks,status,note,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (booking_id, booking["total"], trx_id, payer_phone,
                 str(receipt_path.relative_to(ROOT)) if receipt_path else None,
                 ocr, verdict, json.dumps(checks), status, note, now_iso()),
            )
        except sqlite3.IntegrityError:
            conn.close()
            if receipt_path and receipt_path.exists():
                receipt_path.unlink()
            return self._error("This transaction ID has already been used", 409)

        if verdict == "verified":
            new_status = "confirmed"
        elif verdict == "review":
            new_status = "review"
        else:
            new_status = "rejected"
            conn.execute("INSERT OR IGNORE INTO blocked_trx(trx_id,reason,created_at) VALUES(?,?,?)",
                         (trx_id, note, now_iso()))
        conn.execute("UPDATE bookings SET status=? WHERE id=?", (new_status, booking_id))
        conn.commit()
        conn.close()

        return self._json({
            "verdict": verdict, "status": new_status, "message": note, "checks": checks,
            "ref": booking["ref"], "amount": booking["total"],
            "pass": customer_pass_code(booking_id, booking["ref"]),
        })

    # ---------------- auth ----------------
    def _login(self, body):
        role = body.get("role", "stylist")
        username = (body.get("username") or "").strip().lower()
        password = body.get("password") or ""
        if role not in ("stylist", "admin"):
            return self._error("Unknown role")
        conn = db()
        table = "stylists" if role == "stylist" else "admins"
        row = conn.execute(f"SELECT * FROM {table} WHERE username=?", (username,)).fetchone()
        if not row or not check_password(password, row["password_hash"]):
            conn.close()
            return self._error("Wrong username or password", 401)
        if role == "stylist" and not row["active"]:
            conn.close()
            return self._error("This stylist account is deactivated", 403)
        conn.close()
        token = create_session(role, row["id"])
        name = row["name"] if role == "stylist" else row["username"]
        self.send_response(200)
        body_out = json.dumps({"ok": True, "role": role, "name": name,
                               "redirect": "/stylist" if role == "stylist" else "/admin"}).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body_out)))
        self._set_session_cookie(token, self.headers.get("Origin") == "null")
        self._cors()
        self.end_headers()
        self.wfile.write(body_out)

    # ---------------- stylist API ----------------
    def _stylist_post(self, path, body, stylist):
        conn = db()
        if path == "/api/stylist/complete":
            bid = int(body.get("booking_id", 0))
            row = conn.execute("SELECT * FROM bookings WHERE id=? AND stylist_id=?",
                               (bid, stylist["id"])).fetchone()
            if not row:
                conn.close()
                return self._error("Booking not found", 404)
            if row["status"] in ("cancelled", "rejected"):
                conn.close()
                return self._error("Cannot complete a cancelled booking")
            conn.execute("UPDATE bookings SET status='completed' WHERE id=?", (bid,))
            conn.commit()
            conn.close()
            return self._json({"ok": True})
        if path == "/api/stylist/checkin":
            # stylist can also self check-in from their page (method recorded as "self")
            conn.close()
            return self._attendance_action(stylist["id"], "self")
        if path == "/api/stylist/verify":
            conn.close()
            return self._verify_customer(body, stylist)
        if path == "/api/stylist/profile":
            try:
                bio = (body.get("bio") or "").strip()[:600]
                specialty = (body.get("specialty") or "").strip()[:120]
                phone = re.sub(r"\D", "", body.get("phone") or "")[:24] or None
                photo = clean_photo(body.get("photo"))
                if "remove_photo" in body and body.get("remove_photo"):
                    photo = ""
            except ValueError as e:
                conn.close()
                return self._error(str(e))
            conn.execute("UPDATE stylists SET bio=?,specialty=?,phone=?,photo=? WHERE id=?",
                         (bio, specialty, phone, photo, stylist["id"]))
            conn.commit()
            profile = stylist_profile(conn, stylist["id"])
            conn.close()
            return self._json({"ok": True, "message": "Profile updated", "profile": profile})
        conn.close()
        return self._error("not found", 404)

    def _verify_customer(self, body, stylist):
        """Verify a customer's signed booking pass QR and return their live status."""
        code = (body.get("code") or "").strip()
        ref = (body.get("ref") or "").strip().upper()
        bid = None
        if code:
            bid, err = parse_customer_pass(code)
            if err:
                return self._json({"valid": False, "error": err})
        elif ref:
            conn = db()
            row = conn.execute("SELECT id,ref FROM bookings WHERE UPPER(ref)=?", (ref,)).fetchone()
            conn.close()
            if not row:
                return self._json({"valid": False, "error": "No booking with that reference"})
            bid, ref = row["id"], row["ref"]
        else:
            return self._json({"valid": False, "error": "Scan a customer QR or enter a booking reference"})

        conn = db()
        row = conn.execute(
            "SELECT b.id,b.ref,b.date,b.time,b.duration_min,b.total,b.status,b.notes,b.stylist_id,"
            "c.name AS customer,c.phone,c.email,s.name AS stylist,t.name AS tier "
            "FROM bookings b JOIN customers c ON c.id=b.customer_id "
            "JOIN stylists s ON s.id=b.stylist_id JOIN tiers t ON t.id=b.tier_id "
            "WHERE b.id=?", (bid,)).fetchone()
        if not row:
            conn.close()
            return self._json({"valid": False, "error": "Booking not found"})
        booking = dict(row)
        booking["services"] = [dict(x) for x in conn.execute(
            "SELECT sv.name,bi.amount FROM booking_items bi JOIN services sv ON sv.id=bi.service_id "
            "WHERE bi.booking_id=?", (bid,))]
        pay = conn.execute(
            "SELECT status,verdict,note,trx_id,amount FROM payments WHERE booking_id=? "
            "ORDER BY id DESC LIMIT 1", (bid,)).fetchone()
        conn.close()

        status = booking["status"]
        states = {
            "confirmed": ("ok", "Payment verified — confirmed for this appointment", True),
            "completed": ("done", "Service already completed", False),
            "review": ("pending", "Receipt pending admin review — do not start yet", False),
            "awaiting_receipt": ("unpaid", "No Telebirr payment received yet", False),
            "rejected": ("blocked", "Payment / booking rejected", False),
            "cancelled": ("blocked", "Booking was cancelled", False),
        }
        state, message, can_serve = states.get(status, ("pending", f"Status: {status}", False))
        booking["payment"] = dict(pay) if pay else None
        booking["pass"] = customer_pass_code(booking["id"], booking["ref"])
        return self._json({
            "valid": True, "state": state, "message": message, "can_serve": can_serve,
            "mine": booking["stylist_id"] == stylist["id"],
            "booking": booking, "pass": booking["pass"],
        })

    def _attendance_action(self, stylist_id, method):
        date = today_str()
        conn = db()
        row = conn.execute("SELECT * FROM attendance WHERE stylist_id=? AND date=?",
                           (stylist_id, date)).fetchone()
        stamp = dt.datetime.now().strftime("%H:%M")
        if not row:
            conn.execute("INSERT INTO attendance(stylist_id,date,check_in,method) VALUES(?,?,?,?)",
                         (stylist_id, date, stamp, method))
            action = "checked in"
        elif not row["check_out"]:
            conn.execute("UPDATE attendance SET check_out=?, method=? WHERE id=?",
                         (stamp, method, row["id"]))
            action = "checked out"
        else:
            conn.close()
            return self._json({"ok": False, "message": f"Already completed: {row['check_in']} → {row['check_out']}"})
        conn.commit()
        row = conn.execute("SELECT * FROM attendance WHERE stylist_id=? AND date=?",
                           (stylist_id, date)).fetchone()
        conn.close()
        return self._json({"ok": True, "action": action, "attendance": dict(row)})

    # ---------------- admin API ----------------
    def _admin_post(self, path, body, admin):
        conn = db()

        if path == "/api/admin/bookings/action":
            bid = int(body.get("booking_id", 0))
            action = body.get("action")
            row = conn.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
            if not row:
                conn.close()
                return self._error("Booking not found", 404)
            if action == "approve":
                pay = conn.execute("SELECT id FROM payments WHERE booking_id=? ORDER BY id DESC LIMIT 1",
                                   (bid,)).fetchone()
                if not pay:
                    conn.close()
                    return self._error("No payment attached")
                conn.execute("UPDATE payments SET status='verified', verdict='verified', "
                             "note='Approved by admin' WHERE id=?", (pay["id"],))
                conn.execute("UPDATE bookings SET status='confirmed' WHERE id=?", (bid,))
                msg = "Payment approved, booking confirmed"
            elif action == "reject":
                pay = conn.execute("SELECT id,trx_id FROM payments WHERE booking_id=? ORDER BY id DESC LIMIT 1",
                                   (bid,)).fetchone()
                if pay:
                    conn.execute("UPDATE payments SET status='rejected', verdict='fake', "
                                 "note='Rejected by admin' WHERE id=?", (pay["id"],))
                    conn.execute("INSERT OR IGNORE INTO blocked_trx(trx_id,reason,created_at) VALUES(?,?,?)",
                                 (pay["trx_id"], "Rejected by admin", now_iso()))
                conn.execute("UPDATE bookings SET status='rejected' WHERE id=?", (bid,))
                msg = "Payment rejected as fake, booking rejected"
            elif action == "cancel":
                conn.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
                msg = "Booking cancelled"
            elif action == "complete":
                conn.execute("UPDATE bookings SET status='completed' WHERE id=?", (bid,))
                msg = "Booking marked completed"
            elif action == "reassign":
                sid = int(body.get("stylist_id", 0))
                ok = conn.execute("SELECT id FROM stylists WHERE id=? AND active=1", (sid,)).fetchone()
                if not ok:
                    conn.close()
                    return self._error("Stylist not found")
                conn.execute("UPDATE bookings SET stylist_id=? WHERE id=?", (sid, bid))
                msg = "Customer reassigned"
            else:
                conn.close()
                return self._error("Unknown action")
            conn.commit()
            conn.close()
            return self._json({"ok": True, "message": msg})

        if path == "/api/admin/attendance/scan":
            sid, date, err = parse_attendance_code(body.get("code", ""))
            if err:
                conn.close()
                return self._error(err)
            conn.close()
            return self._attendance_action(sid, "qr")

        if path == "/api/admin/attendance/manual":
            sid = int(body.get("stylist_id", 0))
            row = conn.execute("SELECT id FROM stylists WHERE id=?", (sid,)).fetchone()
            if not row:
                conn.close()
                return self._error("Stylist not found")
            conn.close()
            return self._attendance_action(sid, "manual")

        if path == "/api/admin/stylists":
            name = (body.get("name") or "").strip()
            username = (body.get("username") or "").strip().lower()
            password = body.get("password") or CONFIG.get("stylist_password_default", "1234")
            tier_id = int(body.get("tier_id") or 1)
            if not name or not username:
                conn.close()
                return self._error("Name and username are required")
            try:
                conn.execute(
                    "INSERT INTO stylists(name,username,password_hash,tier_id,phone,active,created_at) "
                    "VALUES(?,?,?,?,?,1,?)",
                    (name, username, hash_password(password), tier_id,
                     re.sub(r"\D", "", body.get("phone") or "") or None, now_iso()),
                )
            except sqlite3.IntegrityError:
                conn.close()
                return self._error("Username already exists", 409)
            conn.commit()
            conn.close()
            return self._json({"ok": True, "message": f"Stylist {name} added"})

        if path.startswith("/api/admin/stylists/"):
            sid = int(path.rsplit("/", 1)[1])
            row = conn.execute("SELECT id FROM stylists WHERE id=?", (sid,)).fetchone()
            if not row:
                conn.close()
                return self._error("Stylist not found", 404)
            action = body.get("action")
            if action == "reset_password":
                conn.execute("UPDATE stylists SET password_hash=? WHERE id=?",
                             (hash_password(body.get("password") or CONFIG.get(
                                 "stylist_password_default", "1234")), sid))
                msg = "Password reset"
            elif action == "deactivate":
                conn.execute("UPDATE stylists SET active=0 WHERE id=?", (sid,))
                msg = "Stylist deactivated"
            elif action == "activate":
                conn.execute("UPDATE stylists SET active=1 WHERE id=?", (sid,))
                msg = "Stylist activated"
            elif action == "tier":
                conn.execute("UPDATE stylists SET tier_id=? WHERE id=?",
                             (int(body.get("tier_id")), sid))
                msg = "Tier updated"
            elif action == "update_profile":
                try:
                    name = (body.get("name") or "").strip()[:80]
                    if not name:
                        raise ValueError("Name is required")
                    bio = (body.get("bio") or "").strip()[:600]
                    specialty = (body.get("specialty") or "").strip()[:120]
                    phone = re.sub(r"\D", "", body.get("phone") or "")[:24] or None
                    tier_id = int(body.get("tier_id") or 1)
                    photo = clean_photo(body.get("photo"))
                    if body.get("remove_photo"):
                        photo = ""
                    active = 0 if body.get("active") is False else 1
                except (ValueError, TypeError) as e:
                    conn.close()
                    return self._error(str(e) or "Invalid profile")
                conn.execute(
                    "UPDATE stylists SET name=?,tier_id=?,phone=?,bio=?,specialty=?,photo=?,active=? WHERE id=?",
                    (name, tier_id, phone, bio, specialty, photo, active, sid))
                msg = "Profile updated"
            else:
                conn.close()
                return self._error("Unknown action")
            conn.commit()
            conn.close()
            return self._json({"ok": True, "message": msg})

        conn.close()
        return self._error("not found", 404)

    # ---------------- admin GET (override) ----------------
    def _api_get_admin(self, path, qs, admin):
        def q(name, default=None):
            v = qs.get(name, [default])
            return v[0] if v else default
        conn = db()

        if path == "/api/admin/overview":
            rev = conn.execute("SELECT COALESCE(SUM(amount),0) AS s FROM payments WHERE status='verified'").fetchone()["s"]
            pending = conn.execute("SELECT COUNT(*) AS c FROM bookings WHERE status IN ('review','awaiting_receipt')").fetchone()["c"]
            today_b = conn.execute("SELECT COUNT(*) AS c FROM bookings WHERE date=?", (today_str(),)).fetchone()["c"]
            customers = conn.execute("SELECT COUNT(*) AS c FROM customers").fetchone()["c"]
            status_rows = conn.execute("SELECT status,COUNT(*) AS c FROM bookings GROUP BY status").fetchall()
            by_day = conn.execute(
                "SELECT substr(created_at,1,10) AS day, SUM(amount) AS s, COUNT(*) AS n "
                "FROM payments WHERE status='verified' AND created_at >= date('now','-13 days') "
                "GROUP BY day ORDER BY day").fetchall()
            by_service = conn.execute(
                "SELECT sv.name, COUNT(*) AS n, SUM(bi.amount) AS s FROM booking_items bi "
                "JOIN services sv ON sv.id=bi.service_id JOIN bookings b ON b.id=bi.booking_id "
                "WHERE b.status NOT IN ('cancelled','rejected') GROUP BY sv.name ORDER BY s DESC").fetchall()
            by_stylist = conn.execute(
                "SELECT st.id, st.name, t.name AS tier, COUNT(b.id) AS bookings, "
                "COALESCE(SUM(CASE WHEN p.status='verified' THEN p.amount END),0) AS revenue, "
                "(SELECT COUNT(*) FROM attendance a WHERE a.stylist_id=st.id) AS days_present "
                "FROM stylists st LEFT JOIN tiers t ON t.id=st.tier_id "
                "LEFT JOIN bookings b ON b.stylist_id=st.id AND b.status NOT IN ('cancelled','rejected') "
                "LEFT JOIN payments p ON p.booking_id=b.id "
                "GROUP BY st.id ORDER BY revenue DESC").fetchall()
            conn.close()
            return self._json({
                "revenue": rev, "pending_receipts": pending, "bookings_today": today_b,
                "customers": customers,
                "by_status": {r["status"]: r["c"] for r in status_rows},
                "by_day": [dict(r) for r in by_day],
                "by_service": [dict(r) for r in by_service],
                "by_stylist": [dict(r) for r in by_stylist],
            })

        if path == "/api/admin/bookings":
            status = q("status", "")
            sql = ("SELECT b.*, c.name AS customer, c.phone, st.name AS stylist, t.name AS tier, "
                   "(SELECT status FROM payments p WHERE p.booking_id=b.id ORDER BY p.id DESC LIMIT 1) AS pay_status, "
                   "(SELECT verdict FROM payments p WHERE p.booking_id=b.id ORDER BY p.id DESC LIMIT 1) AS verdict, "
                   "(SELECT id FROM payments p WHERE p.booking_id=b.id ORDER BY p.id DESC LIMIT 1) AS payment_id "
                   "FROM bookings b JOIN customers c ON c.id=b.customer_id "
                   "JOIN stylists st ON st.id=b.stylist_id JOIN tiers t ON t.id=b.tier_id ")
            args = ()
            if status:
                sql += "WHERE b.status=? "
                args = (status,)
            sql += "ORDER BY b.date DESC, b.time DESC LIMIT 300"
            rows = [dict(r) for r in conn.execute(sql, args)]
            for r in rows:
                r["services"] = [dict(x) for x in conn.execute(
                    "SELECT sv.name,bi.amount FROM booking_items bi JOIN services sv ON sv.id=bi.service_id "
                    "WHERE bi.booking_id=?", (r["id"],))]
            conn.close()
            return self._json({"bookings": rows})

        if path.startswith("/api/admin/payments/") and path.endswith("/receipt"):
            pid = int(path.split("/")[4])
            row = conn.execute("SELECT receipt_path,ocr_text,checks,verdict,note,trx_id,amount,status "
                               "FROM payments WHERE id=?", (pid,)).fetchone()
            conn.close()
            if not row:
                return self._error("not found", 404)
            if not row["receipt_path"]:
                return self._error("No receipt", 404)
            f = ROOT / row["receipt_path"]
            if not f.exists():
                return self._error("Receipt file missing", 404)
            ctype = mimetypes.guess_type(str(f))[0] or "image/jpeg"
            return self._bytes(f.read_bytes(), ctype)

        if path == "/api/admin/payments/meta":
            pid = int(q("id", "0"))
            row = conn.execute("SELECT id,trx_id,amount,verdict,checks,note,ocr_text,status,created_at "
                               "FROM payments WHERE id=?", (pid,)).fetchone()
            conn.close()
            if not row:
                return self._error("not found", 404)
            out = dict(row)
            try:
                out["checks"] = json.loads(out["checks"] or "[]")
            except Exception:
                out["checks"] = []
            return self._json(out)

        if path == "/api/admin/customers":
            rows = [dict(r) for r in conn.execute(
                "SELECT c.id,c.name,c.phone,c.email,c.created_at,"
                "(SELECT COUNT(*) FROM bookings b WHERE b.customer_id=c.id AND b.status NOT IN ('cancelled','rejected')) AS visits,"
                "(SELECT COALESCE(SUM(p.amount),0) FROM payments p JOIN bookings b2 ON b2.id=p.booking_id "
                " WHERE b2.customer_id=c.id AND p.status='verified') AS spend,"
                "(SELECT MAX(date) FROM bookings b3 WHERE b3.customer_id=c.id) AS last_visit "
                "FROM customers c ORDER BY spend DESC, visits DESC")]
            conn.close()
            return self._json({"customers": rows})

        if path == "/api/admin/attendance/calendar":
            first, ndays = parse_month(q("month"))
            last = first + dt.timedelta(days=ndays - 1)
            conn = db()
            stylists = [dict(r) for r in conn.execute(
                "SELECT s.id,s.name,t.name AS tier FROM stylists s LEFT JOIN tiers t ON t.id=s.tier_id "
                "ORDER BY s.id")]
            rows = [dict(r) for r in conn.execute(
                "SELECT a.*,s.name FROM attendance a JOIN stylists s ON s.id=a.stylist_id "
                "WHERE a.date BETWEEN ? AND ? ORDER BY a.date",
                (first.isoformat(), last.isoformat()))]
            conn.close()
            cells = {}
            per = {str(s["id"]): {"id": s["id"], "name": s["name"], "tier": s["tier"],
                                  "days_present": 0, "hours": 0.0} for s in stylists}
            for r in rows:
                key = str(r["stylist_id"])
                cells.setdefault(r["date"], {})[key] = {
                    "check_in": r["check_in"], "check_out": r["check_out"],
                    "method": r["method"], "name": r["name"],
                }
                if key in per:
                    per[key]["days_present"] += 1
                    h = _shift_hours(r["check_in"], r["check_out"])
                    if h is not None:
                        per[key]["hours"] += h
            summary = []
            for s in stylists:
                item = dict(per[str(s["id"])])
                item["hours"] = round(item["hours"], 1)
                item["rate"] = round(item["days_present"] / ndays * 100) if ndays else 0
                summary.append(item)
            return self._json({
                "month": first.strftime("%Y-%m"), "days_in_month": ndays,
                "offset": first.weekday(), "today": today_str(),
                "stylists": stylists, "cells": cells, "summary": summary,
                "total_marks": sum(x["days_present"] for x in summary),
            })

        if path == "/api/admin/attendance/summary":
            try:
                days = int(q("days", "14"))
            except ValueError:
                days = 14
            conn.close()
            return self._json(attendance_summary(days))

        if path == "/api/admin/attendance":
            date = q("date", today_str())
            rows = [dict(r) for r in conn.execute(
                "SELECT a.*, s.name, t.name AS tier FROM attendance a "
                "JOIN stylists s ON s.id=a.stylist_id LEFT JOIN tiers t ON t.id=s.tier_id "
                "WHERE a.date=? ORDER BY a.check_in", (date,))]
            all_stylists = [dict(r) for r in conn.execute(
                "SELECT s.id,s.name,s.active,t.name AS tier FROM stylists s "
                "LEFT JOIN tiers t ON t.id=s.tier_id ORDER BY s.id")]
            conn.close()
            return self._json({"date": date, "attendance": rows, "stylists": all_stylists,
                               "today": today_str()})

        if path == "/api/admin/stylists":
            rows = [dict(r) for r in conn.execute(
                "SELECT s.id,s.name,s.username,s.phone,s.active,s.created_at,"
                "s.bio,s.specialty,s.photo,s.tier_id,t.name AS tier "
                "FROM stylists s LEFT JOIN tiers t ON t.id=s.tier_id ORDER BY s.id")]
            conn.close()
            return self._json({"stylists": rows})

        if path.startswith("/api/admin/stylists/"):
            sid = int(path.rsplit("/", 1)[1])
            profile = stylist_profile(conn, sid)
            conn.close()
            if not profile:
                return self._error("Stylist not found", 404)
            return self._json({"profile": profile})

        conn.close()
        return self._error("not found", 404)

    # patch GET to include admin routes with auth
    def _api_get(self, path, qs):  # noqa: F811
        if path.startswith("/api/admin/"):
            admin = self._require("admin")
            if not admin:
                return self._error("unauthorized", 401)
            return self._api_get_admin(path, qs, admin)
        if path.startswith("/api/stylist/"):
            stylist = self._require("stylist")
            if not stylist:
                return self._error("unauthorized", 401)
            if path == "/api/stylist/dashboard":
                return self._stylist_dashboard(stylist)
            if path == "/api/stylist/attendance":
                conn = db()
                wh = conn.execute("SELECT name FROM tiers WHERE id=?", (stylist["tier_id"],)).fetchone()
                conn.close()
                data = attendance_calendar_month(stylist["id"], qs.get("month", [None])[0])
                data["stylist"] = {"id": stylist["id"], "name": stylist["name"],
                                   "tier": wh["name"] if wh else ""}
                return self._json(data)
            if path == "/api/stylist/profile":
                conn = db()
                profile = stylist_profile(conn, stylist["id"])
                conn.close()
                return self._json({"profile": profile})
            return self._error("not found", 404)
        return self._api_get_public(path, qs)

    def _api_get_public(self, path, qs):
        def q(name, default=None):
            v = qs.get(name, [default])
            return v[0] if v else default

        if path == "/api/shop":
            conn = db()
            tiers = [dict(r) for r in conn.execute("SELECT id,name FROM tiers ORDER BY id")]
            services = [dict(r) for r in conn.execute("SELECT id,name,duration_min FROM services ORDER BY id")]
            prices = [dict(r) for r in conn.execute("SELECT tier_id,service_id,amount FROM prices")]
            stylists = [dict(r) for r in conn.execute(
                "SELECT s.id,s.name,s.tier_id,t.name AS tier,s.bio,s.specialty,s.photo FROM stylists s "
                "LEFT JOIN tiers t ON t.id=s.tier_id WHERE s.active=1 ORDER BY s.id")]
            conn.close()
            return self._json({
                "merchant": CONFIG["merchant"], "tiers": tiers, "services": services,
                "prices": prices, "stylists": stylists,
                "telebirr_mode": CONFIG["telebirr"].get("mode", "test"),
                "telebirr_ready": (
                    CONFIG["telebirr"].get("mode") == "live"
                    and all(CONFIG["telebirr"].get(k) for k in ("app_id", "merchant_id", "secret_key"))
                ),
            })

        if path == "/api/slots":
            date = q("date") or today_str()
            stylist = q("stylist_id", "any")
            try:
                duration = max(1, min(int(q("duration", "60")), 600))
                tier_id = int(q("tier_id")) if q("tier_id") else None
                if stylist != "any":
                    stylist = int(stylist)
                parsed_date = dt.date.fromisoformat(date)
                if parsed_date < dt.date.today():
                    return self._json({"date": date, "slots": []})
                slots = available_slots(date, stylist, duration, tier_id)
                next_date = None
                if not slots:
                    day = parsed_date
                    for _ in range(14):
                        day += dt.timedelta(days=1)
                        if available_slots(day.isoformat(), stylist, duration, tier_id):
                            next_date = day.isoformat()
                            break
            except (TypeError, ValueError):
                return self._error("Invalid slot request")
            return self._json({"date": date, "slots": slots, "next_date": next_date})

        if path == "/api/pass":
            ref = (q("ref") or "").strip().upper()
            if not ref:
                return self._error("Enter your booking reference")
            conn = db()
            row = conn.execute(
                "SELECT b.id,b.ref,b.date,b.time,b.total,b.status,s.name AS stylist "
                "FROM bookings b JOIN stylists s ON s.id=b.stylist_id WHERE UPPER(b.ref)=?", (ref,)).fetchone()
            conn.close()
            if not row:
                return self._error("No booking found with that reference", 404)
            out = dict(row)
            out["pass"] = customer_pass_code(row["id"], row["ref"])
            return self._json(out)

        if path.startswith("/api/bookings/"):
            bid = int(path.rsplit("/", 1)[1])
            conn = db()
            row = conn.execute(
                "SELECT b.id,b.ref,b.date,b.time,b.total,b.status,c.name AS customer,"
                "s.name AS stylist,t.name AS tier FROM bookings b "
                "JOIN customers c ON c.id=b.customer_id JOIN stylists s ON s.id=b.stylist_id "
                "JOIN tiers t ON t.id=b.tier_id WHERE b.id=?", (bid,)).fetchone()
            if not row:
                conn.close()
                return self._error("not found", 404)
            items = [dict(r) for r in conn.execute(
                "SELECT sv.name,bi.amount FROM booking_items bi JOIN services sv ON sv.id=bi.service_id "
                "WHERE bi.booking_id=?", (bid,))]
            payment = conn.execute(
                "SELECT status,verdict,note FROM payments WHERE booking_id=? "
                "ORDER BY id DESC LIMIT 1", (bid,)).fetchone()
            conn.close()
            out = dict(row)
            out["services"] = items
            out["payment"] = dict(payment) if payment else None
            out["pass"] = customer_pass_code(bid, row["ref"])
            return self._json(out)

        if path == "/api/me":
            sess = self._session()
            if not sess:
                return self._json({"user": None})
            user = self._require(sess["user_type"])
            return self._json({"user": {"role": sess["user_type"], **(user or {})} if user else None})

        return self._error("not found", 404)

    def _stylist_dashboard(self, stylist):
        conn = db()
        date = today_str()
        today_rows = [dict(r) for r in conn.execute(
            "SELECT b.id,b.ref,b.date,b.time,b.total,b.status,c.name AS customer,c.phone,"
            "GROUP_CONCAT(sv.name, ', ') AS services "
            "FROM bookings b JOIN customers c ON c.id=b.customer_id "
            "JOIN booking_items bi ON bi.booking_id=b.id JOIN services sv ON sv.id=bi.service_id "
            "WHERE b.stylist_id=? AND b.date=? GROUP BY b.id ORDER BY b.time",
            (stylist["id"], date))]
        upcoming = [dict(r) for r in conn.execute(
            "SELECT b.id,b.ref,b.date,b.time,b.total,b.status,c.name AS customer "
            "FROM bookings b JOIN customers c ON c.id=b.customer_id "
            "WHERE b.stylist_id=? AND b.date>? AND b.status NOT IN ('cancelled','rejected') "
            "ORDER BY b.date,b.time LIMIT 20", (stylist["id"], date))]
        attendance = conn.execute("SELECT * FROM attendance WHERE stylist_id=? AND date=?",
                                  (stylist["id"], date)).fetchone()
        history = [dict(r) for r in conn.execute(
            "SELECT date,check_in,check_out FROM attendance WHERE stylist_id=? "
            "ORDER BY date DESC LIMIT 7", (stylist["id"],))]
        tier = conn.execute("SELECT name FROM tiers WHERE id=?", (stylist["tier_id"],)).fetchone()
        month_stats = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(b.total),0) AS t FROM bookings b "
            "WHERE b.stylist_id=? AND b.status IN ('confirmed','completed') "
            "AND b.date >= date('now','start of month')", (stylist["id"],)).fetchone()
        conn.close()
        return self._json({
            "stylist": {"id": stylist["id"], "name": stylist["name"],
                        "tier": tier["name"] if tier else "",
                        "phone": stylist["phone"], "bio": stylist["bio"],
                        "specialty": stylist["specialty"], "photo": stylist["photo"]},
            "today": today_rows, "upcoming": upcoming,
            "attendance": dict(attendance) if attendance else None,
            "attendance_history": history,
            "qr": attendance_code(stylist["id"]),
            "month": dict(month_stats),
        })


# --------------------------------------------------------------------------- main

def run():
    init_db()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Harlow & Co. server on http://127.0.0.1:{PORT}  "
          f"(admin: /admin-login, stylist: /stylist-login, booking: /customer)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
