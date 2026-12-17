from datetime import datetime, timedelta, timezone

import pytest

from leadhunter import db, replies
from leadhunter.send import Sender, business_days_between, due_followups, in_window, warmup_cap
from tests.conftest import CFG, add_lead
from tests.fake_gmail import FakeGmail

SENDER = "me@outreach.co.uk"
MON_9AM = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)   # 09:00 London in December


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)


def seed(conn, pid="a", email="jo@apex.co.uk", approval="approved", audience="smb", name=None):
    add_lead(conn, pid, name=name or f"Lead {pid}", stage="written", email=email, audience=audience)
    for step in (1, 2, 3):
        conn.execute("INSERT INTO messages (place_id, audience, step, to_email, subject, body, status, approval, decided_at)"
                     " VALUES (?,?,?,?,?,?, 'draft', ?, ?)",
                     (pid, audience, step, email, "quick one" if step == 1 else "Re: quick one", f"body {step}",
                      approval if step == 1 else "auto", db.now_iso()))
    conn.commit()


def sender(conn, gmail, clock, cfg=None, tests=None):
    return Sender(conn, cfg or (CFG | {"send_mode": "send"}), gmail, SENDER, tests, now=clock.now, sleep=clock.sleep)


# --- pure helpers -------------------------------------------------------------------

def test_window_and_business_days():
    assert in_window(CFG, MON_9AM)
    assert not in_window(CFG, MON_9AM.replace(hour=12))
    assert not in_window(CFG, MON_9AM + timedelta(days=5))                     # Saturday
    assert in_window(CFG, datetime(2026, 6, 15, 7, 45, tzinfo=timezone.utc))    # 08:45 BST
    assert business_days_between(datetime(2026, 12, 11).date(), datetime(2026, 12, 16).date()) == 3  # Fri -> Wed


def test_warmup_ramp(conn):
    today = MON_9AM.date()
    assert warmup_cap(conn, CFG, today) == 10
    for days, cap in ((6, 10), (7, 20), (14, 35), (21, 50), (60, 50)):
        db.kv_set(conn, "first_send_date", (today - timedelta(days=days)).isoformat())
        assert warmup_cap(conn, CFG, today) == cap


# --- sending --------------------------------------------------------------------------

def test_only_approved_drafts_send_with_headers(conn):
    seed(conn, "a")
    seed(conn, "b", email="x@b.co.uk", approval="pending")
    g, clock = FakeGmail(SENDER), Clock(MON_9AM)
    res = sender(conn, g, clock).run()
    assert len(g.sent) == 1 and len(res.sent) == 1
    h = g.headers_of(g.sent[0])
    assert h["To"] == "jo@apex.co.uk" and h["List-Unsubscribe"] == f"<mailto:{SENDER}?subject=unsubscribe>"
    m = conn.execute("SELECT * FROM messages WHERE place_id='a' AND step=1").fetchone()
    assert m["status"] == "sent" and m["thread_id"] and m["rfc822_id"] and m["sent_at"]
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "active"
    assert db.kv_get(conn, "first_send_date") == "2026-12-14"


def test_warmup_cap_and_random_gaps(conn):
    for i in range(12):
        seed(conn, f"p{i}", email=f"a{i}@x{i}.co.uk")
    g, clock = FakeGmail(SENDER), Clock(MON_9AM)
    sender(conn, g, clock).run()
    assert len(g.sent) == 10                               # week 1 cap
    gap = (clock.t - MON_9AM).total_seconds() / 9
    assert 120 <= gap <= 360


def test_nothing_outside_window(conn):
    seed(conn, "a")
    g = FakeGmail(SENDER)
    res = sender(conn, g, Clock(MON_9AM.replace(hour=14))).run()
    assert not g.sent and "outside the send window" in res.note


def test_draft_mode_creates_gmail_drafts_only(conn):
    seed(conn, "a")
    g = FakeGmail(SENDER)
    res = sender(conn, g, Clock(MON_9AM.replace(hour=20)), cfg=CFG).run()
    assert not g.sent and len(g.drafts) == 1 and len(res.drafted) == 1
    assert conn.execute("SELECT gmail_draft_id FROM messages WHERE step=1").fetchone()[0]


def test_suppressed_domain_is_never_sent(conn):
    seed(conn, "a", email="jo@apex.co.uk")
    db.suppress(conn, "boss@apex.co.uk", "opted out")
    g = FakeGmail(SENDER)
    res = sender(conn, g, Clock(MON_9AM)).run()
    assert not g.sent and "suppressed" in res.skipped[0]


def test_test_recipients_replace_real_addresses(conn):
    seed(conn, "a")
    g = FakeGmail(SENDER)
    sender(conn, g, Clock(MON_9AM), tests=["me+test1@gmail.com"]).run()
    assert g.headers_of(g.sent[0])["To"] == "me+test1@gmail.com"


def test_paused_sends_nothing(conn):
    seed(conn, "a")
    db.kv_set(conn, "paused", "bounce rate 5%")
    g = FakeGmail(SENDER)
    assert "paused" in sender(conn, g, Clock(MON_9AM)).run().note and not g.sent


def send_first(conn, g, when):
    seed(conn, "a")
    sender(conn, g, Clock(when)).run()
    return conn.execute("SELECT * FROM messages WHERE step=1").fetchone()


def test_followup_lands_in_same_thread_after_three_business_days(conn):
    g = FakeGmail(SENDER)
    first = send_first(conn, g, MON_9AM - timedelta(days=4))            # Thursday before
    assert not due_followups(conn, CFG, (MON_9AM - timedelta(days=3)).date())   # Friday: 1 business day
    sender(conn, g, Clock(MON_9AM + timedelta(days=1))).run()            # Tuesday: 3 business days
    fu = conn.execute("SELECT * FROM messages WHERE step=2").fetchone()
    assert fu["status"] == "sent" and fu["thread_id"] == first["thread_id"]
    h = g.headers_of(g.sent[-1])
    assert h["In-Reply-To"] == first["rfc822_id"] and h["Subject"] == "Re: quick one"
    assert conn.execute("SELECT crm_status FROM leads").fetchone()[0] == "Follow-up 1 sent"


# --- replies / stop logic -----------------------------------------------------------------

@pytest.mark.parametrize("frm,subject,headers,body,kind", [
    ("Jo <jo@apex.co.uk>", "Re: quick one", {}, "Sounds good, send it over.", "replied"),
    ("Jo <jo@apex.co.uk>", "Re: quick one", {}, "No thanks, we're sorted.", "opted_out"),
    ("Jo <jo@apex.co.uk>", "Re: quick one", {}, "Please remove me from your list", "opted_out"),
    ("Jo <jo@apex.co.uk>", "Re: quick one", {}, "Not interested.", "opted_out"),
    ("Jo <jo@apex.co.uk>", "Re: quick one", {}, "Yes please!\n\nOn Mon, 14 Dec, Emmanuel wrote:\n> just reply 'no thanks'", "replied"),
    ("Jo <jo@apex.co.uk>", "Automatic reply: quick one", {}, "I'm away until Monday", "auto"),
    ("Jo <jo@apex.co.uk>", "Re: quick one", {"auto-submitted": "auto-replied"}, "Thanks for your email", "auto"),
    ("Jo <jo@apex.co.uk>", "Out of Office: quick one", {}, "Back on the 5th", "auto"),
    ("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification (Failure)", {}, "Address not found", "bounced"),
    ("postmaster@apex.co.uk", "Undeliverable: quick one", {}, "550 no such user", "bounced"),
    ("Jo <jo@apex.co.uk>", "unsubscribe", {}, "", "opted_out"),
])
def test_classify(frm, subject, headers, body, kind):
    assert replies.classify(frm, subject, headers, body) == kind


def started(conn):
    g = FakeGmail(SENDER)
    first = send_first(conn, g, MON_9AM)
    return g, first


def test_reply_stops_sequence(conn):
    g, first = started(conn)
    g.incoming(first["thread_id"], "Jo <jo@apex.co.uk>", "Re: quick one", "Yes, go on then.")
    found = replies.run(conn, g, SENDER)
    assert [k for _, k in found] == ["replied"]
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "replied"
    assert not due_followups(conn, CFG, (MON_9AM + timedelta(days=10)).date())
    assert conn.execute("SELECT handled FROM replies").fetchone()[0] == 0     # shows in the dashboard


def test_no_thanks_suppresses_forever(conn):
    g, first = started(conn)
    g.incoming(first["thread_id"], "jo@apex.co.uk", "Re: quick one", "no thanks")
    replies.run(conn, g, SENDER)
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "opted_out"
    assert db.is_suppressed(conn, "jo@apex.co.uk") and db.is_suppressed(conn, "someone.else@apex.co.uk")


def test_out_of_office_does_not_stop(conn):
    g, first = started(conn)
    g.incoming(first["thread_id"], "jo@apex.co.uk", "Automatic reply: quick one", "Away", **{"Auto-Submitted": "auto-replied"})
    assert replies.run(conn, g, SENDER) == []
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "active"


def test_bounce_in_thread(conn):
    g, first = started(conn)
    g.incoming(first["thread_id"], "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
               "Delivery Status Notification (Failure)", "Your message to jo@apex.co.uk couldn't be delivered.")
    replies.run(conn, g, SENDER)
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "bounced"
    assert db.is_suppressed(conn, "jo@apex.co.uk")


def test_bounce_outside_thread_and_pause(conn):
    g, first = started(conn)
    b = g.incoming("other", "postmaster@apex.co.uk", "Undeliverable", "Delivery to jo@apex.co.uk failed")
    g.search_results["mailer-daemon"] = [b["id"]]
    replies.run(conn, g, SENDER)
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "bounced"
    assert db.kv_get(conn, "paused")                      # 1 bounce of 1 send = 100% > 3%
    assert db.kv_get(conn, "alert_pending") == "1"


def test_one_click_unsubscribe(conn):
    g, first = started(conn)
    u = g.incoming("new", "Jo <jo@apex.co.uk>", "unsubscribe", "")
    g.search_results["subject:unsubscribe"] = [u["id"]]
    replies.run(conn, g, SENDER)
    assert db.is_suppressed(conn, "jo@apex.co.uk")


def test_reply_recorded_once(conn):
    g, first = started(conn)
    g.incoming(first["thread_id"], "jo@apex.co.uk", "Re: quick one", "Call me")
    replies.run(conn, g, SENDER)
    replies.run(conn, g, SENDER)
    assert conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0] == 1


def test_draft_mode_notices_manual_send(conn):
    seed(conn, "a")
    g = FakeGmail(SENDER)
    sender(conn, g, Clock(MON_9AM), cfg=CFG).run()                  # creates a Gmail draft
    m = conn.execute("SELECT * FROM messages WHERE step=1").fetchone()
    g._store({"From": SENDER, "Subject": "quick one", "Message-ID": "<x@outreach.co.uk>"}, "body 1", m["thread_id"])
    replies.sync_sent_drafts(conn, g, SENDER)
    m = conn.execute("SELECT * FROM messages WHERE step=1").fetchone()
    assert m["status"] == "sent" and m["rfc822_id"] == "<x@outreach.co.uk>"
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "active"
