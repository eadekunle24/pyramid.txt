"""Stage 4.9 / 9.6: the daily report email, the LinkedIn list, and the pipeline export."""
from __future__ import annotations

import csv
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from leadhunter import db, discover, replies
from leadhunter.gmail import build_raw

DROP_LABELS = [("no_website", "no website"), ("not_ltd", "not Ltd/LLP"), ("no_email", "no email"),
               ("tier_c", "tier C"), ("chain", "chain"), ("too_big", "too big (25+ staff)"),
               ("inhouse_dev", "has in-house dev"), ("competitor", "web agency (competitor)")]


def gmail_link(sender: str, thread_id: str | None) -> str:
    return f"https://mail.google.com/mail/u/{sender}/#all/{thread_id}" if thread_id else ""


def csv_rows(path: Path) -> int:
    try:
        with open(path, encoding="utf-8") as f:
            return max(sum(1 for _ in f) - 1, 0)
    except FileNotFoundError:
        return 0


def build(conn, cfg: dict, sender: str, exports: Path, today: date | None = None) -> str:
    today = today or date.today()
    day = today.isoformat()
    lines = [f"LeadHunter report, {today:%A %d %B %Y}", ""]

    paused = db.kv_get(conn, "paused")
    if paused:
        lines += [f"!! SENDING IS PAUSED: {paused}", "   Check the bounces, then clear with: python -m leadhunter resume", ""]

    hot = conn.execute("SELECT r.*, l.name, l.audience FROM replies r JOIN leads l USING (place_id)"
                       " WHERE r.kind='replied' AND r.handled=0 ORDER BY r.received_at").fetchall()
    lines.append(f"REPLIES ({len(hot)})")
    for r in hot:
        lines += [f"  HOT [{r['audience']}] {r['name']}: \"{' '.join((r['snippet'] or '').split())[:160]}\"",
                  f"      {gmail_link(sender, r['thread_id'])}"]
    if not hot:
        lines.append("  none waiting")
    lines.append("")

    for aud in discover.AUDIENCES:
        new = conn.execute("SELECT COUNT(*) FROM leads WHERE audience=? AND substr(created_at,1,10)=?",
                           (aud, day)).fetchone()[0]
        drops = dict(conn.execute("SELECT drop_reason, COUNT(*) FROM leads WHERE audience=? AND substr(created_at,1,10)=?"
                                  " AND drop_reason IS NOT NULL GROUP BY drop_reason", (aud, day)).fetchall())
        written = conn.execute("SELECT COUNT(*) FROM leads WHERE audience=? AND substr(created_at,1,10)=? AND"
                               " stage='written'", (aud, day)).fetchone()[0]
        lines.append(f"{aud.upper()}: {new} new leads today, {written} reached a draft")
        lines.append("  dropped: " + (", ".join(f"{label} {drops[k]}" for k, label in DROP_LABELS if drops.get(k)) or "none"))
    lines.append("")

    def q(sql: str, *args) -> int:
        return conn.execute(sql, args).fetchone()[0]

    pending = q("SELECT COUNT(*) FROM messages WHERE step=1 AND approval='pending' AND status='draft'")
    in_gmail = q("SELECT COUNT(*) FROM messages WHERE gmail_draft_id IS NOT NULL AND status='draft'")
    firsts = q("SELECT COUNT(*) FROM messages WHERE step=1 AND status='sent' AND substr(sent_at,1,10)=?", day)
    follows = q("SELECT COUNT(*) FROM messages WHERE step>1 AND status='sent' AND substr(sent_at,1,10)=?", day)
    lines += [f"Drafts waiting for approval in the dashboard: {pending}",
              f"Gmail drafts waiting for you to send: {in_gmail}",
              f"First emails sent today: {firsts}",
              f"Follow-ups sent today: {follows}"]
    bounced, sent, rate = replies.bounce_rate(conn)
    opt = q("SELECT COUNT(*) FROM replies WHERE kind='opted_out' AND substr(received_at,1,10)=?", day)
    lines += [f"Bounces (7 days): {bounced} of {sent} sent, {rate:.1%}" + ("  << over 3%" if rate > 0.03 else ""),
              f"Opt-outs today: {opt}",
              f"Places API this month: {db.api_count(conn, 'places')}/{cfg['places_monthly_cap']}", ""]
    lines += [f"call_or_visit.csv: {csv_rows(exports / 'call_or_visit.csv')} rows (check TPS/CTPS before calling)",
              f"manual_concepts.csv: {csv_rows(exports / 'manual_concepts.csv')} rows",
              f"linkedin_today.csv: {csv_rows(exports / 'linkedin_today.csv')} rows"]
    return "\n".join(lines) + "\n"


def send_report(gmail, cfg: dict, sender: str, to: str, text: str, today: date | None = None) -> None:
    today = today or date.today()
    subject = f"LeadHunter report {today:%d %b}"
    gmail.send(build_raw(cfg["sender_name"], sender, to, subject, text))


def send_alert(gmail, cfg: dict, sender: str, to: str, text: str) -> None:
    gmail.send(build_raw(cfg["sender_name"], sender, to, "LeadHunter ALERT: sending paused", text))


# --- LinkedIn list (manual only; nothing on LinkedIn is automated) ---------------

LINKEDIN_FIELDS = ["founder", "agency", "city", "score", "reason", "linkedin_search_url", "company_page", "note"]


def linkedin_url(first: str | None, last: str | None, agency: str) -> str:
    words = " ".join(x for x in (first, last, agency) if x)
    return "https://www.linkedin.com/search/results/people/?keywords=" + quote(words)


def linkedin_rows(conn, today: date, limit: int = 10) -> list[dict]:
    """Up to 10 agencies a day not yet listed. Unemailable ones (sole traders, unmatched) first,
    then the best-scoring agencies; agencies already excluded are skipped."""
    rows = conn.execute(
        "SELECT l.*, f.linkedin_url FROM leads l LEFT JOIN site_facts f USING (place_id) WHERE l.audience='agency'"
        " AND (l.linkedin_listed_on IS NULL OR l.linkedin_listed_on=?) AND l.stage NOT IN ('excluded')"
        " ORDER BY (l.linkedin_listed_on=?) DESC, (l.stage='linkedin_only') DESC, COALESCE(l.score,0) DESC LIMIT ?",
        (today.isoformat(), today.isoformat(), limit)).fetchall()
    out = []
    for r in rows:
        reasons = json.loads(r["reasons_json"] or "[]")
        founder = " ".join(x for x in (r["founder_first_name"], r["founder_last_name"]) if x)
        note = (f"Hi {r['founder_first_name']}, " if r["founder_first_name"] else "Hi, ") + \
            f"I build white-label websites for agencies like {r['name']}. Happy to connect."
        out.append({"place_id": r["place_id"], "founder": founder, "agency": r["name"], "city": r["city"],
                    "score": r["score"], "reason": reasons[0] if reasons else (r["match_note"] or ""),
                    "linkedin_search_url": linkedin_url(r["founder_first_name"], r["founder_last_name"], r["name"]),
                    "company_page": r["linkedin_url"] or "", "note": note})
    return out


def write_linkedin(conn, path: Path, today: date | None = None, dry_run: bool = False) -> list[dict]:
    today = today or date.today()
    rows = linkedin_rows(conn, today)
    if dry_run:
        return rows
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(LINKEDIN_FIELDS)
        for r in rows:
            w.writerow([r[k] for k in LINKEDIN_FIELDS])
    for r in rows:
        conn.execute("UPDATE leads SET linkedin_listed_on=? WHERE place_id=?", (today.isoformat(), r["place_id"]))
    conn.commit()
    return rows


# --- pipeline.csv ----------------------------------------------------------------

PIPELINE_FIELDS = ["audience", "name", "niche", "city", "website", "email", "phone", "company_number",
                   "founder", "score", "tier", "stage", "crm_status", "outcome", "first_sent", "reasons"]


def export_pipeline(conn, path: Path) -> int:
    rows = conn.execute(
        "SELECT l.*, o.status outcome, (SELECT sent_at FROM messages m WHERE m.place_id=l.place_id AND step=1"
        " AND status='sent') first_sent FROM leads l LEFT JOIN outcomes o USING (place_id)"
        " ORDER BY l.audience, COALESCE(l.score,-1) DESC").fetchall()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(PIPELINE_FIELDS)
        for r in rows:
            founder = " ".join(x for x in (r["founder_first_name"], r["founder_last_name"]) if x)
            w.writerow([r["audience"], r["name"], r["niche"], r["city"], r["website"], r["email"], r["phone"],
                        r["company_number"], founder, r["score"], r["tier"], r["stage"], r["crm_status"],
                        r["outcome"], r["first_sent"], "; ".join(json.loads(r["reasons_json"] or "[]"))])
    return len(rows)
