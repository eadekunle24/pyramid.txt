import json
from datetime import date

from leadhunter import audit, score
from tests.conftest import add_lead

TODAY = date(2026, 12, 17)


def facts(conn, pid, **kw):
    cols = {"place_id": pid} | kw
    conn.execute(f"INSERT INTO site_facts ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(cols.values()))
    conn.commit()


def test_smb_scoring_table(conn):
    add_lead(conn, "a", stage="audited", rating=4.8, review_count=112, website="http://apex.wixsite.com/home",
             email="info@apex.wixsite.com", date_of_creation="2026-03-01")
    facts(conn, "a", https=0, viewport=0, copyright_year=2019, builder="Wix", perf=31, seo=72, audit_status="ok")
    [(lead, s, tier, why)] = score.run(conn, today=TODAY)
    # 25 reviews + 15 perf + 10 seo + 15 viewport + 10 copyright + 10 https + 10 builder + 15 new + 5 own domain = 115 -> 100
    assert s == 100 and tier == "A"
    assert any("strong reviews" in w for w in why) and any("new company" in w for w in why)
    assert conn.execute("SELECT stage FROM leads").fetchone()[0] == "scored"


def test_tiers_and_poor_rating(conn):
    add_lead(conn, "b", stage="audited", rating=3.1, review_count=8)
    facts(conn, "b", https=1, viewport=1, perf=40, seo=90, audit_status="ok")
    [(_, s, tier, why)] = score.run(conn, today=TODAY)
    assert s == 0 and tier == "C"   # 15 - 20 = -5, floored at 0
    assert conn.execute("SELECT drop_reason FROM leads").fetchone()[0] == "tier_c"


def test_audit_failure_is_noted_not_dropped(conn):
    add_lead(conn, "c", stage="audited", rating=4.5, review_count=40)
    facts(conn, "c", https=1, viewport=0, audit_status="audit_failed")
    [(_, s, tier, why)] = score.run(conn, today=TODAY)
    assert s == 40 and tier == "B" and any("audit failed" in w for w in why)


def test_chain_excluded(conn):
    for i in range(3):
        add_lead(conn, f"k{i}", name="Kwik Roof", stage="audited")
    add_lead(conn, "n", name="Nando's", stage="audited")
    res = {l["place_id"]: (s, t) for l, s, t, _ in score.run(conn, today=TODAY)}
    assert all(res[k] == (0, "X") for k in ("k0", "k1", "k2", "n"))
    assert conn.execute("SELECT COUNT(*) FROM leads WHERE drop_reason='chain'").fetchone()[0] == 4


def test_agency_scoring_table(conn):
    add_lead(conn, "g", audience="agency", stage="audited")
    facts(conn, "g", sells_web_design=1, inhouse_dev=0, hiring_dev=1, team_size=6, services_json=json.dumps(["SEO", "social media"]),
          portfolio_builders_json=json.dumps([{"url": "x", "builder": "Squarespace"}]))
    [(_, s, tier, why)] = score.run(conn, today=TODAY)
    assert s == 100 and tier == "A"   # 40 + 25 + 15 + 10 + 10


def test_agency_exclusions_and_penalty(conn):
    add_lead(conn, "dev", name="Dev Shop", audience="agency", stage="audited")
    facts(conn, "dev", sells_web_design=1, inhouse_dev=1, services_json="[]")
    add_lead(conn, "comp", name="Pixel Builders", audience="agency", stage="audited")
    facts(conn, "comp", sells_web_design=1, inhouse_dev=0, services_json="[]")
    add_lead(conn, "pr", name="Loud PR", audience="agency", stage="audited")
    facts(conn, "pr", sells_web_design=0, inhouse_dev=0, services_json=json.dumps(["PPC"]), team_size=4)
    res = {l["place_id"]: (s, t, w) for l, s, t, w in score.run(conn, today=TODAY)}
    assert res["dev"][1] == "X" and res["comp"][1] == "X"
    assert res["pr"][0] == 5 and res["pr"][1] == "C"   # -20 + 15 + 10
    drops = dict(conn.execute("SELECT place_id, drop_reason FROM leads").fetchall())
    assert drops["dev"] == "inhouse_dev" and drops["comp"] == "competitor"


def test_every_scored_lead_has_readable_reasons(conn):
    add_lead(conn, "q", stage="audited", rating=4.1, review_count=12)
    facts(conn, "q", https=1, viewport=1, perf=80, seo=95)
    score.run(conn, today=TODAY)
    row = conn.execute("SELECT score, reasons_json FROM leads").fetchone()
    assert row[0] == 10 and json.loads(row[1]) == ["+10 good reviews (4.1 from 12)"]


# --- audit ---------------------------------------------------------------------

PSI = {"lighthouseResult": {"categories": {"performance": {"score": 0.31}, "seo": {"score": 0.72},
                                           "accessibility": {"score": 0.8}},
                            "audits": {"largest-contentful-paint": {"numericValue": 6420}}}}


class Resp:
    def __init__(self, code, data=None):
        self.status_code, self._d = code, data

    def json(self):
        return self._d


class Sess:
    def __init__(self, seq):
        self.seq, self.calls = list(seq), []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        return self.seq.pop(0)


def test_audit_parse():
    assert audit.parse(PSI) == {"perf": 31, "seo": 72, "a11y": 80, "lcp": 6.4}


def test_audit_retries_once_then_marks_failed(conn):
    add_lead(conn, "a", stage="enriched")
    add_lead(conn, "b", stage="enriched")
    facts(conn, "a")
    facts(conn, "b")
    s = Sess([Resp(500), Resp(200, PSI), Resp(500), Resp(500)])
    audit.run(conn, "KEY", session=s, sleep=lambda x: None)
    rows = {r[0]: r[1:] for r in conn.execute("SELECT place_id, perf, audit_status FROM site_facts")}
    assert rows["a"] == (31, "ok") and rows["b"] == (None, "audit_failed")
    assert ("strategy", "mobile") in s.calls[0] and ("category", "seo") in s.calls[0]
    assert conn.execute("SELECT COUNT(*) FROM leads WHERE stage='audited'").fetchone()[0] == 2
