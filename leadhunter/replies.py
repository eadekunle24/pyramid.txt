"""Stage 4.8: stop logic. Reads every active thread; replies, opt-outs and bounces stop the sequence."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from leadhunter import db
from leadhunter.gmail import header, plain_body

log = logging.getLogger("leadhunter.replies")

BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster|mail delivery (subsystem|system)", re.I)
BOUNCE_SUBJECT = re.compile(r"delivery status notification|undeliver|delivery has failed|mail delivery failed|"
                            r"returned mail|failure notice|address not found|message not delivered", re.I)
OOO_SUBJECT = re.compile(r"out of (the )?office|automatic reply|auto[- ]?reply|autoreply|away from (the )?office|"
                         r"on (annual )?leave|on holiday|i'?m away|currently away|auto[- ]?response", re.I)
OPT_OUT = re.compile(r"\bunsubscribe\b|\bno,? thanks?\b|\bno thank you\b|\bremove\b|\bstop\b|\bnot interested\b", re.I)
QUOTE_START = re.compile(r"^(on .+wrote:|-+\s*original message\s*-+|from:\s.+|sent from my )", re.I | re.M)
BOUNCE_RATE_LIMIT = 0.03


def strip_quoted(body: str) -> str:
    """Only what they wrote: drop '>' lines and everything after 'On ... wrote:' / 'From:' blocks."""
    m = QUOTE_START.search(body or "")
    text = body[:m.start()] if m else (body or "")
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(">")).strip()


def classify(from_addr: str, subject: str, headers: dict[str, str], body: str) -> str:
    """bounced | auto | opted_out | replied (SPEC 4.8, checked in that order)."""
    if BOUNCE_FROM.search(from_addr) or BOUNCE_SUBJECT.search(subject):
        return "bounced"
    auto = (headers.get("auto-submitted", "no").lower() not in ("", "no")
            or "x-autoreply" in headers or "x-autorespond" in headers
            or headers.get("precedence", "").lower() in ("auto_reply", "auto-reply")
            or OOO_SUBJECT.search(subject))
    if auto:
        return "auto"
    own = strip_quoted(body)
    # Our own subject comes back as "Re: ...", so only a subject they wrote themselves counts.
    own_subject = "" if re.match(r"\s*(re|fwd?|aw|sv):", subject, re.I) else subject
    if OPT_OUT.search(own) or OPT_OUT.search(own_subject):
        return "opted_out"
    return "replied"


def _addr(value: str) -> str:
    m = re.search(r"[\w.+'-]+@[\w.-]+", value or "")
    return m.group(0).lower() if m else (value or "").lower()


def _apply(conn, lead: dict, kind: str) -> None:
    pid, aud = lead["place_id"], lead["audience"]
    if kind == "bounced":
        db.set_outcome(conn, pid, "bounced", aud)
        db.suppress(conn, lead["email"], "bounced", aud)
    elif kind == "opted_out":
        db.set_outcome(conn, pid, "opted_out", aud)
        db.suppress(conn, lead["email"], "opted out", aud)
        conn.execute("UPDATE leads SET crm_status='Opted out' WHERE place_id=?", (pid,))
    elif kind == "replied":
        db.set_outcome(conn, pid, "replied", aud)
        conn.execute("UPDATE leads SET crm_status='Replied' WHERE place_id=?", (pid,))
    conn.commit()


def _record(conn, lead, thread_id, msg, kind, from_addr, body) -> bool:
    """Store a reply once. Returns False if it was already recorded."""
    received = datetime.fromtimestamp(int(msg.get("internalDate", "0")) / 1000, timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT OR IGNORE INTO replies (place_id, audience, thread_id, gmail_message_id, from_addr, snippet, kind,"
        " received_at, handled) VALUES (?,?,?,?,?,?,?,?,?)",
        (lead["place_id"], lead["audience"], thread_id, msg["id"], from_addr,
         (strip_quoted(body) or msg.get("snippet", ""))[:400], kind, received, 1 if kind == "auto" else 0))
    conn.commit()
    return cur.rowcount == 1


def sync_sent_drafts(conn, gmail, sender: str) -> int:
    """Draft mode: notice when I've sent a drafted email from Gmail myself, so follow-ups can be timed."""
    n = 0
    rows = conn.execute("SELECT * FROM messages WHERE status='draft' AND gmail_draft_id IS NOT NULL").fetchall()
    for m in rows:
        thread = gmail.get_thread(m["thread_id"])
        for msg in thread.get("messages", []):
            if "SENT" in msg.get("labelIds", []) and _addr(header(msg, "From")) == sender.lower() \
                    and header(msg, "Subject").strip().lower() == (m["subject"] or "").strip().lower():
                sent = datetime.fromtimestamp(int(msg.get("internalDate", "0")) / 1000, timezone.utc)
                conn.execute("UPDATE messages SET status='sent', gmail_message_id=?, rfc822_id=?, sent_at=? WHERE id=?",
                             (msg["id"], header(msg, "Message-ID"), sent.isoformat(timespec="seconds"), m["id"]))
                if m["step"] == 1:
                    db.set_outcome(conn, m["place_id"], "active", m["audience"])
                    db.kv_set(conn, "first_send_date", db.kv_get(conn, "first_send_date") or sent.date().isoformat())
                conn.execute("UPDATE leads SET crm_status=? WHERE place_id=?",
                             ({1: "Emailed", 2: "Follow-up 1 sent", 3: "Follow-up 2 sent"}[m["step"]], m["place_id"]))
                conn.commit()
                n += 1
                break
    return n


def run(conn, gmail, sender: str, dry_run: bool = False) -> list[tuple[dict, str]]:
    """Check every active thread. Returns [(lead, kind)] for new non-auto messages."""
    if not dry_run:
        sync_sent_drafts(conn, gmail, sender)
    found = []
    threads = conn.execute(
        "SELECT DISTINCT m.thread_id, l.* FROM messages m JOIN leads l USING (place_id)"
        " JOIN outcomes o USING (place_id) WHERE o.status='active' AND m.thread_id IS NOT NULL AND m.status='sent'"
    ).fetchall()
    for row in threads:
        lead = dict(row)
        thread = gmail.get_thread(row["thread_id"])
        worst = None
        for msg in thread.get("messages", []):
            from_addr = header(msg, "From")
            if _addr(from_addr) == sender.lower():
                continue
            hdrs = {h["name"].lower(): h["value"] for h in (msg.get("payload") or {}).get("headers", [])}
            body = plain_body(msg)
            kind = classify(from_addr, header(msg, "Subject"), hdrs, body)
            if dry_run:
                found.append((lead, kind))
                continue
            if _record(conn, lead, row["thread_id"], msg, kind, from_addr, body) and kind != "auto":
                found.append((lead, kind))
            if kind != "auto":
                order = ["replied", "opted_out", "bounced"]
                worst = kind if worst is None or order.index(kind) > order.index(worst) else worst
        if worst and not dry_run:
            _apply(conn, lead, worst)

    # Some bounces arrive outside the original thread: match the failed address in the body.
    active = conn.execute("SELECT l.* FROM leads l JOIN outcomes o USING (place_id) WHERE o.status='active'").fetchall()
    if active:
        for msg_id in gmail.search("from:(mailer-daemon OR postmaster) newer_than:3d"):
            msg = gmail.get_message(msg_id)
            body = plain_body(msg).lower()
            for row in active:
                if row["email"] and row["email"].lower() in body:
                    lead = dict(row)
                    if dry_run:
                        found.append((lead, "bounced"))
                    elif _record(conn, lead, msg.get("threadId"), msg, "bounced", header(msg, "From"), body):
                        _apply(conn, lead, "bounced")
                        found.append((lead, "bounced"))
        # One-click unsubscribes (List-Unsubscribe mailto) arrive as new emails titled "unsubscribe".
        by_email = {r["email"].lower(): dict(r) for r in active if r["email"]}
        for msg_id in gmail.search("subject:unsubscribe newer_than:7d"):
            msg = gmail.get_message(msg_id)
            lead = by_email.get(_addr(header(msg, "From")))
            if not lead:
                continue
            if dry_run:
                found.append((lead, "opted_out"))
            elif _record(conn, lead, msg.get("threadId"), msg, "opted_out", header(msg, "From"), plain_body(msg)):
                _apply(conn, lead, "opted_out")
                found.append((lead, "opted_out"))
    if not dry_run:
        check_bounce_rate(conn)
    return found


def bounce_rate(conn, days: int = 7) -> tuple[int, int, float]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    sent = conn.execute("SELECT COUNT(*) FROM messages WHERE status='sent' AND sent_at >= ?", (since,)).fetchone()[0]
    bounced = conn.execute("SELECT COUNT(*) FROM replies WHERE kind='bounced' AND received_at >= ?", (since,)).fetchone()[0]
    return bounced, sent, (bounced / sent if sent else 0.0)


def check_bounce_rate(conn) -> bool:
    """Pause all sending if bounces in the last 7 days exceed 3% of sends. Returns True if paused now."""
    bounced, sent, rate = bounce_rate(conn)
    if sent and rate > BOUNCE_RATE_LIMIT and not db.kv_get(conn, "paused"):
        db.kv_set(conn, "paused", f"bounce rate {rate:.1%} ({bounced}/{sent}) on {db.now_iso()[:10]}")
        db.kv_set(conn, "alert_pending", "1")
        log.error("Sending PAUSED: bounce rate %.1f%% (%d of %d)", rate * 100, bounced, sent)
        return True
    return False
