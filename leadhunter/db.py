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
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS site_facts (
    place_id TEXT PRIMARY KEY REFERENCES leads(place_id) ON DELETE CASCADE,
    https INTEGER, viewport INTEGER, copyright_year INTEGER, builder TEXT,
    contact_form INTEGER, booking INTEGER, summary TEXT,
    perf INTEGER, seo INTEGER, a11y INTEGER, lcp REAL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    place_id TEXT REFERENCES leads(place_id),
    audience TEXT,
    step INTEGER CHECK (step IN (1, 2, 3)),
    subject TEXT, body TEXT,
    status TEXT CHECK (status IN ('draft', 'sent', 'failed')),
    gmail_message_id TEXT, thread_id TEXT, rfc822_id TEXT, sent_at TEXT
);
CREATE TABLE IF NOT EXISTS outcomes (
    place_id TEXT PRIMARY KEY REFERENCES leads(place_id),
    audience TEXT,
    status TEXT CHECK (status IN ('active', 'replied', 'opted_out', 'bounced', 'finished')),
    updated_at TEXT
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


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# Columns added after a table may already exist in a deployed DB.
_ADDED_COLUMNS = {
    "leads": {"audience": "TEXT NOT NULL DEFAULT 'smb'", "founder_first_name": "TEXT",
              "founder_last_name": "TEXT", "directors_json": "TEXT"},
    "messages": {"audience": "TEXT"},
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
