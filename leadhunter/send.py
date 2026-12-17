"""Stage 4.7: send approved first emails and due follow-ups from my own Gmail.

send_mode: draft  -> approved emails become Gmail drafts (I press send in Gmail); due follow-ups
                     become drafts in the same thread. Nothing is sent by code.
send_mode: send   -> approved first emails and due follow-ups are sent, inside the send window,
                     Mon-Fri, with random 2-6 minute gaps, under the warm-up ramp.
Only drafts approved in the dashboard are ever used (SPEC 10.2).
"""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from leadhunter import db, replies
from leadhunter.gmail import build_raw, header

log = logging.getLogger("leadhunter.send")
LONDON = ZoneInfo("Europe/London")
STEP_STATUS = {1: "Emailed", 2: "Follow-up 1 sent", 3: "Follow-up 2 sent"}
STOPPED = ("Call booked", "Won", "Lost", "Opted out", "Replied")


def warmup_cap(conn, cfg: dict, today: date) -> int:
    first = db.kv_get(conn, "first_send_date")
    if not first:
        return 10
    weeks = (today - date.fromisoformat(first)).days // 7
    return [10, 20, 35][weeks] if weeks < 3 else int(cfg["daily_new_leads"])


def in_window(cfg: dict, now: datetime) -> bool:
    local = now.astimezone(LONDON)
    if local.weekday() >= 5:
        return False
    start, end = cfg["send_window"].split("-")
    hm = local.strftime("%H:%M")
    return start <= hm < end


def business_days_between(start: date, end: date) -> int:
    days, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            days += 1
    return days


def first_emails_today(conn, today: date) -> dict[str, int]:
    rows = conn.execute("SELECT audience, COUNT(*) c FROM messages WHERE step=1 AND status='sent' AND"
                        " substr(sent_at,1,10)=? GROUP BY audience", (today.isoformat(),)).fetchall()
    return {r["audience"]: r["c"] for r in rows}


def due_followups(conn, cfg: dict, today: date) -> list[dict]:
    """Follow-ups whose time has come for leads still active, oldest first."""
    gaps = cfg.get("followup_days", [3, 8])
    rows = conn.execute(
        "SELECT f.*, s.sent_at first_sent, s.thread_id first_thread, s.rfc822_id first_rfc, l.email lead_email,"
        " l.crm_status FROM messages f JOIN messages s ON s.place_id=f.place_id AND s.step=1 AND s.status='sent'"
        " JOIN leads l ON l.place_id=f.place_id JOIN outcomes o ON o.place_id=f.place_id"
        " WHERE f.step IN (2,3) AND f.status='draft' AND f.gmail_draft_id IS NULL AND o.status='active'"
        " ORDER BY s.sent_at").fetchall()
    out = []
    for r in rows:
        sent_day = datetime.fromisoformat(r["first_sent"]).astimezone(LONDON).date()
        need = gaps[r["step"] - 2]
        if business_days_between(sent_day, today) < need or r["crm_status"] in STOPPED:
            continue
        if r["step"] == 3:  # follow-up 2 only after follow-up 1 went
            prev = conn.execute("SELECT status FROM messages WHERE place_id=? AND step=2", (r["place_id"],)).fetchone()
            if not prev or prev["status"] != "sent":
                continue
        out.append(dict(r))
    return out


def approved_firsts(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT m.*, l.email lead_email, l.score FROM messages m JOIN leads l USING (place_id)"
        " WHERE m.step=1 AND m.approval='approved' AND m.status='draft' AND m.gmail_draft_id IS NULL"
        " ORDER BY m.decided_at, l.score DESC")]


@dataclass
class SendResult:
    drafted: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)
    followups: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    note: str = ""


class Sender:
    def __init__(self, conn, cfg, gmail, sender_email: str, test_recipients: list[str] | None = None,
                 now=lambda: datetime.now(timezone.utc), sleep=time.sleep, rng=random.Random(), dry_run=False):
        self.conn, self.cfg, self.gmail, self.sender = conn, cfg, gmail, sender_email
        self.tests = [t.strip() for t in (test_recipients or []) if t.strip()]
        self.now, self.sleep, self.rng, self.dry = now, sleep, rng, dry_run
        self.res = SendResult()

    def recipient(self, m: dict) -> str:
        if self.tests:  # M5 test mode: real leads never receive anything
            return self.tests[sum(map(ord, m["place_id"])) % len(self.tests)]
        return m["lead_email"]

    def _blocked(self, m: dict, to: str) -> str | None:
        if db.is_suppressed(self.conn, m["lead_email"]) or db.is_suppressed(self.conn, to):
            return "suppressed"
        o = self.conn.execute("SELECT status FROM outcomes WHERE place_id=?", (m["place_id"],)).fetchone()
        if m["step"] > 1 and (not o or o["status"] != "active"):
            return f"sequence stopped ({o['status'] if o else 'none'})"
        return None

    def deliver(self, m: dict, mode: str) -> bool:
        to = self.recipient(m)
        why = self._blocked(m, to)
        label = f"step {m['step']} to {to} ({m['place_id'][:10]})"
        if why:
            self.res.skipped.append(f"{label}: {why}")
            if not self.dry:
                self.conn.execute("UPDATE messages SET status='failed', error=? WHERE id=?", (why, m["id"]))
                self.conn.commit()
            return False
        if self.dry:
            (self.res.drafted if mode == "draft" else self.res.sent).append(f"[dry run] {label}: {m['subject']}")
            return True
        thread = m.get("first_thread") if m["step"] > 1 else None
        raw = build_raw(self.cfg["sender_name"], self.sender, to, m["subject"], m["body"],
                        in_reply_to=m.get("first_rfc"), references=m.get("first_rfc"))
        try:
            if mode == "draft":
                d = self.gmail.create_draft(raw, thread)
                self.conn.execute("UPDATE messages SET gmail_draft_id=?, thread_id=?, to_email=? WHERE id=?",
                                  (d["id"], d["message"]["threadId"], to, m["id"]))
                self.res.drafted.append(label)
            else:
                s = self.gmail.send(raw, thread)
                rfc = header(self.gmail.get_message(s["id"], "metadata"), "Message-ID")
                ts = self.now().isoformat(timespec="seconds")
                self.conn.execute("UPDATE messages SET status='sent', gmail_message_id=?, thread_id=?, rfc822_id=?,"
                                  " sent_at=?, to_email=? WHERE id=?", (s["id"], s["threadId"], rfc, ts, to, m["id"]))
                self.conn.execute("UPDATE leads SET crm_status=? WHERE place_id=?", (STEP_STATUS[m["step"]], m["place_id"]))
                if m["step"] == 1:
                    db.set_outcome(self.conn, m["place_id"], "active", m["audience"])
                    if not db.kv_get(self.conn, "first_send_date"):
                        db.kv_set(self.conn, "first_send_date", self.now().astimezone(LONDON).date().isoformat())
                (self.res.sent if m["step"] == 1 else self.res.followups).append(label)
            self.conn.commit()
            return True
        except Exception as e:
            log.error("Gmail error for %s: %s", label, e)
            self.conn.execute("UPDATE messages SET status='failed', error=? WHERE id=?", (str(e)[:300], m["id"]))
            self.conn.commit()
            return False

    def run(self, once: bool = False) -> SendResult:
        mode = self.cfg.get("send_mode", "draft")
        if db.kv_get(self.conn, "paused"):
            self.res.note = f"sending paused: {db.kv_get(self.conn, 'paused')}"
            return self.res
        if not self.dry:
            replies.run(self.conn, self.gmail, self.sender)   # stop logic before any follow-up
            if db.kv_get(self.conn, "paused"):
                self.res.note = f"sending paused: {db.kv_get(self.conn, 'paused')}"
                return self.res

        if mode == "draft":   # drafts don't go anywhere, so no window or gaps needed
            today = self.now().astimezone(LONDON).date()
            for m in approved_firsts(self.conn) + due_followups(self.conn, self.cfg, today):
                self.deliver(m, "draft")
            return self.res

        first = True
        while in_window(self.cfg, self.now()):
            today = self.now().astimezone(LONDON).date()
            work = due_followups(self.conn, self.cfg, today)
            if not work:
                done = first_emails_today(self.conn, today)
                cap = warmup_cap(self.conn, self.cfg, today)
                agency_cap = min(int(self.cfg.get("agency_daily_new_leads", 10)), cap)
                for m in approved_firsts(self.conn):
                    if sum(done.values()) >= cap:
                        break
                    if m["audience"] == "agency" and done.get("agency", 0) >= agency_cap:
                        continue
                    work = [m]
                    break
            if not work:
                break
            if not first:
                self.sleep(self.rng.uniform(120, 360))
                if not in_window(self.cfg, self.now()):
                    break
            first = False
            self.deliver(work[0], "send")
            if self.dry or once:
                # a dry run shows the next item only, so the loop doesn't repeat it
                break
        if not self.res.sent and not self.res.followups and not in_window(self.cfg, self.now()):
            self.res.note = "outside the send window (Mon-Fri " + self.cfg["send_window"] + " London)"
        return self.res
