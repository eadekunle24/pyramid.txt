from datetime import date, datetime, timedelta, timezone

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from leadhunter import db, report, server
from tests.conftest import CFG, add_lead

PW = "correct horse battery"


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "t.db"
    conn = db.connect(path)
    add_lead(conn, "a", name="Apex <b>Roofing</b>", stage="written", tier="A", score=70, email="jo@apex.co.uk",
             reasons_json='["+25 strong reviews"]', crm_status="Draft")
    add_lead(conn, "g", name="Bright Spark", audience="agency", stage="linkedin_only", score=55,
             founder_first_name="Sarah", founder_last_name="Spark", reasons_json='["+40 sells web design"]')
    conn.execute("INSERT INTO messages (place_id, audience, step, to_email, subject, body, status, approval)"
                 " VALUES ('a','smb',1,'jo@apex.co.uk','quick one','Hi there,\n\nbody','draft','pending')")
    conn.commit()
    app = server.create_app(path, PasswordHasher().hash(PW), CFG, "me@outreach.co.uk")
    client = TestClient(app, base_url="https://testserver")
    yield client, conn
    conn.close()


def login(client):
    r = client.post("/login", json={"password": PW})
    assert r.status_code == 200
    return r


def test_requires_login(setup):
    client, _ = setup
    assert client.get("/api/summary").status_code == 401
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_cookie_flags_and_login(setup):
    client, _ = setup
    cookie = login(client).headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
    assert client.get("/api/summary").json()["places_cap"] == 900
    assert client.get("/").status_code == 200


def test_login_rate_limited(setup):
    client, _ = setup
    for _ in range(5):
        assert client.post("/login", json={"password": "nope"}).status_code == 401
    assert client.post("/login", json={"password": PW}).status_code == 429


def test_approve_skip_undo(setup):
    client, conn = setup
    login(client)
    [d] = client.get("/api/drafts").json()
    assert d["lead"] == "Apex <b>Roofing</b>" and d["reasons"] == ["+25 strong reviews"]   # raw text; page escapes it
    assert client.post(f"/api/drafts/{d['id']}/approve").json()["approval"] == "approved"
    assert client.get("/api/drafts").json() == []
    assert client.post(f"/api/drafts/{d['id']}/skip").status_code == 409
    assert client.post(f"/api/drafts/{d['id']}/reset").json()["approval"] == "pending"
    client.post(f"/api/drafts/{d['id']}/skip")
    assert conn.execute("SELECT crm_status FROM leads WHERE place_id='a'").fetchone()[0] == "Lost"
    old = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(timespec="seconds")
    conn.execute("UPDATE messages SET decided_at=?", (old,))
    conn.commit()
    assert client.post(f"/api/drafts/{d['id']}/reset").status_code == 409     # undo window is 5 minutes


def test_status_change_stops_sequence(setup):
    client, conn = setup
    login(client)
    db.set_outcome(conn, "a", "active", "smb")
    assert client.post("/api/leads/a/status", json={"status": "Won"}).json()["status"] == "Won"
    assert conn.execute("SELECT status FROM outcomes").fetchone()[0] == "finished"
    client.post("/api/leads/a/status", json={"status": "Opted out"})
    assert db.is_suppressed(conn, "jo@apex.co.uk")
    assert client.post("/api/leads/a/status", json={"status": "Bogus"}).status_code == 400


def test_leads_filters_detail_linkedin(setup):
    client, _ = setup
    login(client)
    assert [l["id"] for l in client.get("/api/leads", params={"audience": "agency"}).json()] == ["g"]
    assert [l["id"] for l in client.get("/api/leads", params={"q": "apex", "tier": "A"}).json()] == ["a"]
    detail = client.get("/api/leads/a").json()
    assert detail["reasons"] == ["+25 strong reviews"] and detail["messages"][0]["subject"] == "quick one"
    li = client.get("/api/linkedin").json()
    assert li[0]["founder"] == "Sarah Spark" and "linkedin.com/search/results/people" in li[0]["linkedin_search_url"]


def test_replies_endpoint_and_handled(setup):
    client, conn = setup
    login(client)
    conn.execute("INSERT INTO replies (place_id, audience, thread_id, gmail_message_id, snippet, kind, received_at)"
                 " VALUES ('a','smb','t1','m9','Go on then','replied',?)", (db.now_iso(),))
    conn.commit()
    [r] = client.get("/api/replies").json()
    assert r["gmail_link"].endswith("#all/t1")
    client.post(f"/api/replies/{r['id']}/handled")
    assert client.get("/api/replies").json() == []


def test_report_text(conn, tmp_path):
    add_lead(conn, "a", stage="written", email="jo@apex.co.uk")
    add_lead(conn, "b", name="Nope Ltd", stage="call_or_visit", drop_reason="not_ltd")
    conn.execute("INSERT INTO replies (place_id, audience, thread_id, gmail_message_id, snippet, kind, received_at)"
                 " VALUES ('a','smb','t1','m1','Sounds good','replied',?)", (db.now_iso(),))
    conn.commit()
    text = report.build(conn, CFG, "me@outreach.co.uk", tmp_path)
    assert text.index("REPLIES (1)") < text.index("SMB:")
    assert "HOT [smb] Apex Roofing" in text and "not Ltd/LLP 1" in text
    assert "Places API this month: 0/900" in text


def test_linkedin_list_and_pipeline_export(conn, tmp_path):
    for i in range(12):
        add_lead(conn, f"g{i}", name=f"Agency {i}", audience="agency", stage="scored", score=i)
    add_lead(conn, "x", name="Excluded", audience="agency", stage="excluded")
    rows = report.write_linkedin(conn, tmp_path / "li.csv", today=date(2026, 12, 17))
    assert len(rows) == 10 and rows[0]["agency"] == "Agency 11" and "Excluded" not in [r["agency"] for r in rows]
    again = report.write_linkedin(conn, tmp_path / "li.csv", today=date(2026, 12, 18))
    assert {r["agency"] for r in again} == {"Agency 1", "Agency 0"}     # nobody listed twice
    assert report.export_pipeline(conn, tmp_path / "p.csv") == 13
