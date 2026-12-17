"""Stage 4.4: PageSpeed Insights (mobile). A failed audit is recorded, never a reason to drop."""
from __future__ import annotations

import logging
import time

import requests

from leadhunter import db

log = logging.getLogger("leadhunter.audit")

PSI_URL = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
API_NAME = "pagespeed"
GAP_SECONDS = 4          # ~15/min; the free quota is 240/min and 25k/day, so this stays far inside it
DAILY_CAP = 400


def parse(data: dict) -> dict:
    lh = data.get("lighthouseResult") or {}
    cats = lh.get("categories") or {}
    score = lambda k: round(cats[k]["score"] * 100) if cats.get(k, {}).get("score") is not None else None
    lcp_ms = ((lh.get("audits") or {}).get("largest-contentful-paint") or {}).get("numericValue")
    return {"perf": score("performance"), "seo": score("seo"), "a11y": score("accessibility"),
            "lcp": round(lcp_ms / 1000, 1) if lcp_ms is not None else None}


def fetch(session, api_key: str, url: str) -> dict:
    params = [("url", url), ("strategy", "mobile"), ("category", "performance"), ("category", "seo"),
              ("category", "accessibility"), ("key", api_key)]
    resp = session.get(PSI_URL, params=params, timeout=90)
    if resp.status_code != 200:
        # never include the request URL: it carries the key
        raise RuntimeError(f"PageSpeed {resp.status_code}")
    return parse(resp.json())


def audit_one(session, api_key: str, url: str, sleep=time.sleep) -> dict | None:
    for attempt in range(2):  # retry once
        try:
            return fetch(session, api_key, url)
        except (RuntimeError, requests.RequestException, ValueError) as e:
            log.warning("PageSpeed failed for %s (attempt %d): %s", url, attempt + 1, type(e).__name__)
            if attempt == 0:
                sleep(GAP_SECONDS * 2)
    return None


def run(conn, api_key: str, dry_run: bool = False, session=None, sleep=time.sleep, limit: int | None = None):
    session = session or requests.Session()
    sql = ("SELECT l.place_id, l.name, l.website FROM leads l JOIN site_facts f USING (place_id)"
           " WHERE l.stage = 'enriched' AND f.audit_status IS NULL ORDER BY l.created_at")
    if limit:
        sql += f" LIMIT {int(limit)}"
    rows = conn.execute(sql).fetchall()
    out = []
    today = db.now_iso()[:10]
    for i, r in enumerate(rows):
        if db.api_count(conn, API_NAME, today) >= DAILY_CAP:
            log.warning("PageSpeed daily cap reached; the rest wait until tomorrow")
            break
        if i:
            sleep(GAP_SECONDS)
        if not dry_run:
            db.api_increment(conn, API_NAME, today)
        res = audit_one(session, api_key, r["website"], sleep)
        out.append((dict(r), res))
        if dry_run:
            continue
        if res:
            conn.execute("UPDATE site_facts SET perf=?, seo=?, a11y=?, lcp=?, audit_status='ok' WHERE place_id=?",
                         (res["perf"], res["seo"], res["a11y"], res["lcp"], r["place_id"]))
        else:
            conn.execute("UPDATE site_facts SET audit_status='audit_failed' WHERE place_id=?", (r["place_id"],))
        conn.execute("UPDATE leads SET stage='audited' WHERE place_id=?", (r["place_id"],))
        conn.commit()
    return out
