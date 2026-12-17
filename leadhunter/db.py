"""SQLite schema and small helpers. Schema follows SPEC.md section 5."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    place_id TEXT PRIMARY KEY,
    audience TEXT NOT NULL DEFAULT 'smb',             -- smb | agency
    name TEXT NOT NULL,
    niche TEXT,
    city TEXT,
    address TEXT,
    phone TEXT,
    website TEXT,
    rating REAL,
    review_count INTEGER,
    business_status TEXT,
    legal_status TEXT NOT NULL DEFAULT 'pending',   -- pending | ltd_llp | unknown
    company_number TEXT,
    company_name TEXT,
    company_type TEXT,
    date_of_creation TEXT,
    match_note TEXT,
    founder_first_name TEXT,                          -- agency: from CH officers
    founder_last_name TEXT,
    directors_json TEXT,                              -- agency: all active directors
    email TEXT,
    score INTEGER,
    tier TEXT,
    reasons_json TEXT,
    stage TEXT NOT NULL DEFAULT 'discovered',
    -- discovered > legal_ok > enriched > audited > scored > written; or a dead end:
    -- call_or_visit | linkedin_only | excluded | tier_c
    drop_reason TEXT,          -- no_website | not_ltd | no_email | tier_c | chain | too_big | inhouse_dev | competitor
    crm_status TEXT,           -- dashboard status (Draft, Emailed, ..., Won, Lost, Opted out)
    linkedin_listed_on TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_facts (
    place_id TEXT PRIMARY KEY REFERENCES leads(place_id) ON DELETE CASCADE,
    https INTEGER, viewport INTEGER, copyright_year INTEGER, builder TEXT,
    contact_form INTEGER, booking INTEGER, summary TEXT,
    perf INTEGER, seo INTEGER, a11y INTEGER, lcp REAL,
    emails_json TEXT, pages_fetched INTEGER, enrich_status TEXT, audit_status TEXT,
    -- agency facts (SPEC 9.3)
    sells_web_design INTEGER, services_json TEXT, inhouse_dev INTEGER, hiring_dev INTEGER,
    team_size INTEGER, portfolio_builders_json TEXT, linkedin_url TEXT, team_titles_json TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    place_id TEXT REFERENCES leads(place_id) ON DELETE CASCADE,
    audience TEXT,
    step INTEGER CHECK (step IN (1, 2, 3)),
    to_email TEXT,
    subject TEXT, body TEXT,
    status TEXT CHECK (status IN ('draft', 'sent', 'failed')),
    approval TEXT NOT NULL DEFAULT 'pending',         -- pending | approved | skipped (step 1 only)
    decided_at TEXT,
    gmail_draft_id TEXT,
    gmail_message_id TEXT, thread_id TEXT, rfc822_id TEXT, sent_at TEXT, error TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS outcomes (
    place_id TEXT PRIMARY KEY REFERENCES leads(place_id) ON DELETE CASCADE,
    audience TEXT,
    status TEXT CHECK (status IN ('active', 'replied', 'opted_out', 'bounced', 'finished')),
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    place_id TEXT REFERENCES leads(place_id) ON DELETE CASCADE,
    audience TEXT,
    thread_id TEXT, gmail_message_id TEXT UNIQUE,
    from_addr TEXT, snippet TEXT, kind TEXT,          -- replied | opted_out | bounced | auto
    received_at TEXT, handled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS suppression (
    email TEXT, domain TEXT, audience TEXT, reason TEXT, added_at TEXT
);
CREATE TABLE IF NOT EXISTS api_usage (
    api TEXT NOT NULL, month TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (api, month)
);
CREATE TABLE IF NOT EXISTS runs (
    combo TEXT PRIMARY KEY, audience TEXT, last_run_at TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY, value TEXT
);
-- Tombstone of every place_id ever seen (place_id only, no personal data), so a
-- lead deleted by the 30-day retention sweep is never rediscovered and contacted.
CREATE TABLE IF NOT EXISTS seen_places (
    place_id TEXT PRIMARY KEY, first_seen TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def month_key(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m")


def connect(path: Path | str, check_same_thread: bool = True) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=check_same_thread, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")   # cron jobs and the dashboard write at the same time
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# Columns added after a table may already exist in a deployed DB.
_ADDED_COLUMNS = {
    "leads": {"audience": "TEXT NOT NULL DEFAULT 'smb'", "founder_first_name": "TEXT",
              "founder_last_name": "TEXT", "directors_json": "TEXT", "drop_reason": "TEXT",
              "crm_status": "TEXT", "linkedin_listed_on": "TEXT"},
    "site_facts": {c: "TEXT" for c in ("emails_json", "enrich_status", "audit_status", "services_json",
                                        "portfolio_builders_json", "linkedin_url", "team_titles_json")}
                  | {c: "INTEGER" for c in ("pages_fetched", "sells_web_design", "inhouse_dev",
                                            "hiring_dev", "team_size")},
    "messages": {"audience": "TEXT", "to_email": "TEXT", "approval": "TEXT NOT NULL DEFAULT 'pending'",
                 "decided_at": "TEXT", "gmail_draft_id": "TEXT", "error": "TEXT", "created_at": "TEXT"},
    "outcomes": {"audience": "TEXT"},
    "suppression": {"audience": "TEXT"},
    "runs": {"audience": "TEXT"},
}


def _migrate(conn) -> None:
    for table, cols in _ADDED_COLUMNS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()


# --- api usage -------------------------------------------------------------

def api_count(conn, api: str, month: str | None = None) -> int:
    row = conn.execute(
        "SELECT count FROM api_usage WHERE api = ? AND month = ?", (api, month or month_key())
    ).fetchone()
    return row["count"] if row else 0


def api_increment(conn, api: str, month: str | None = None) -> int:
    month = month or month_key()
    conn.execute(
        "INSERT INTO api_usage (api, month, count) VALUES (?, ?, 1) "
        "ON CONFLICT(api, month) DO UPDATE SET count = count + 1",
        (api, month),
    )
    conn.commit()
    return api_count(conn, api, month)


# --- seen / retention ------------------------------------------------------

def is_seen(conn, place_id: str) -> bool:
    return conn.execute("SELECT 1 FROM seen_places WHERE place_id = ?", (place_id,)).fetchone() is not None


def purge_stale_leads(conn, days: int = 30) -> int:
    """Delete leads older than `days` that have no messages (never contacted). Returns rows deleted.

    place_ids stay in seen_places, so these businesses are never rediscovered."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    cur = conn.execute(
        "DELETE FROM leads WHERE created_at < ? "
        "AND place_id NOT IN (SELECT place_id FROM messages)",
        (cutoff,),
    )
    conn.commit()
    return cur.rowcount


# --- key/value settings ----------------------------------------------------

def kv_get(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
    else:
        conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()


# --- suppression -----------------------------------------------------------

def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower() if email and "@" in email else ""


# Shared mailbox providers: suppressing one address must not block the whole provider.
FREEMAIL = {"gmail.com", "googlemail.com", "hotmail.com", "hotmail.co.uk", "outlook.com", "live.com",
            "live.co.uk", "yahoo.com", "yahoo.co.uk", "icloud.com", "me.com", "aol.com", "btinternet.com",
            "sky.com", "virginmedia.com", "talktalk.net", "protonmail.com", "proton.me", "msn.com"}


def is_suppressed(conn, email: str | None) -> bool:
    """Checked before every send: by exact address, and by domain (except shared freemail domains)."""
    if not email:
        return True
    email = email.strip().lower()
    dom = email_domain(email)
    if conn.execute("SELECT 1 FROM suppression WHERE lower(email) = ?", (email,)).fetchone():
        return True
    if dom and dom not in FREEMAIL and conn.execute(
            "SELECT 1 FROM suppression WHERE lower(domain) = ?", (dom,)).fetchone():
        return True
    return False


def suppress(conn, email: str, reason: str, audience: str | None = None) -> None:
    email = (email or "").strip().lower()
    if not email or conn.execute("SELECT 1 FROM suppression WHERE email = ?", (email,)).fetchone():
        return
    dom = email_domain(email)
    conn.execute("INSERT INTO suppression (email, domain, audience, reason, added_at) VALUES (?,?,?,?,?)",
                 (email, None if dom in FREEMAIL else dom, audience, reason, now_iso()))
    conn.commit()


def set_outcome(conn, place_id: str, status: str, audience: str | None = None) -> None:
    conn.execute("INSERT INTO outcomes (place_id, audience, status, updated_at) VALUES (?,?,?,?) "
                 "ON CONFLICT(place_id) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at",
                 (place_id, audience, status, now_iso()))
    conn.commit()


def drop(conn, place_id: str, stage: str, reason: str) -> None:
    conn.execute("UPDATE leads SET stage = ?, drop_reason = ? WHERE place_id = ?", (stage, reason, place_id))
    conn.commit()
