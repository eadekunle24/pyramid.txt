from datetime import date

from leadhunter import db, discover
from tests.conftest import FakeResp

CFG = {"places_monthly_cap": 900, "niches": ["roofers", "plumbers"], "cities": ["Manchester", "Bolton"]}


def place(pid, status="OPERATIONAL", name=None):
    return {"id": pid, "displayName": {"text": name or f"Biz {pid}"}, "businessStatus": status,
            "formattedAddress": "1 High St, Manchester M4 1AA, UK", "websiteUri": "https://x.co.uk",
            "rating": 4.5, "userRatingCount": 40}


class FakeSession:
    """Serves pages in order; records request bodies and headers."""
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((json, headers))
        return FakeResp(200, self.pages.pop(0) if self.pages else {"places": []})


def test_follows_pages_skips_non_operational_and_stores(conn):
    s = FakeSession([
        {"places": [place("a"), place("b", "CLOSED_PERMANENTLY")], "nextPageToken": "t1"},
        {"places": [place("c")], "nextPageToken": "t2"},
        {"places": [place("d")], "nextPageToken": "t3"},
        {"places": [place("e")]},  # 4th page must never be requested
    ])
    r = discover.run(conn, CFG, "KEY", niche="roofers", city="Manchester", session=s)
    assert [l["place_id"] for l in r.new] == ["a", "c", "d"]
    assert len(s.calls) == 3
    assert s.calls[0][0]["textQuery"] == "roofers in Manchester"
    assert s.calls[0][0]["regionCode"] == "GB"
    assert s.calls[1][0]["pageToken"] == "t1"
    assert "nextPageToken" in s.calls[0][1]["X-Goog-FieldMask"]
    assert r.skipped_not_operational == 1
    assert db.api_count(conn, "places") == 3
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 3


def test_seen_place_ids_are_never_stored_again(conn):
    discover.run(conn, CFG, "K", niche="roofers", city="Manchester",
                 session=FakeSession([{"places": [place("a")]}]))
    conn.execute("DELETE FROM leads")  # e.g. retention sweep
    r = discover.run(conn, CFG, "K", niche="roofers", city="Manchester",
                     session=FakeSession([{"places": [place("a"), place("b")]}]))
    assert [l["place_id"] for l in r.new] == ["b"]
    assert r.skipped_seen == 1


def test_dry_run_stores_nothing(conn):
    r = discover.run(conn, CFG, "K", niche="roofers", city="Manchester", dry_run=True,
                     session=FakeSession([{"places": [place("a")]}]))
    assert len(r.new) == 1
    assert conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM seen_places").fetchone()[0] == 0


def test_never_exceeds_monthly_cap(conn):
    for _ in range(899):
        db.api_increment(conn, "places")
    s = FakeSession([{"places": [place("a")], "nextPageToken": "t"}, {"places": [place("b")]}])
    r = discover.run(conn, CFG, "K", niche="roofers", city="Manchester", session=s)
    assert len(s.calls) == 1
    assert r.cap_hit
    assert db.api_count(conn, "places") == 900


def test_rotation_prefers_least_recently_run(conn):
    conn.execute("INSERT INTO runs VALUES ('roofers|Manchester', '2026-12-16T06:00:00+00:00')")
    conn.execute("INSERT INTO runs VALUES ('plumbers|Manchester', '2026-12-15T06:00:00+00:00')")
    combos = discover.pick_combos(conn, CFG["niches"], CFG["cities"])
    assert combos[:2] == [("roofers", "Bolton"), ("plumbers", "Bolton")]
    assert combos[-1] == ("roofers", "Manchester")


def test_daily_budget_spreads_remaining_quota(conn):
    # 1 Dec 2026 is a Tuesday: 23 weekdays in December.
    assert discover.daily_call_budget(conn, 900, date(2026, 12, 1)) == 40
    assert discover.daily_call_budget(conn, 900, date(2026, 12, 31)) == 900


def test_retention_purges_old_uncontacted_leads(conn):
    conn.execute("INSERT INTO leads (place_id, name, created_at) VALUES ('old', 'Old', '2026-01-01T00:00:00+00:00')")
    conn.execute("INSERT INTO leads (place_id, name, created_at) VALUES ('mailed', 'M', '2026-01-01T00:00:00+00:00')")
    conn.execute("INSERT INTO messages (place_id, step, status) VALUES ('mailed', 1, 'sent')")
    conn.execute("INSERT INTO leads (place_id, name, created_at) VALUES ('new', 'N', ?)", (db.now_iso(),))
    assert db.purge_stale_leads(conn) == 1
    left = {r[0] for r in conn.execute("SELECT place_id FROM leads")}
    assert left == {"mailed", "new"}
