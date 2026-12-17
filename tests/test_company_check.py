import pytest

from leadhunter import company_check as cc
from leadhunter import db


def lead(name, address="12 High St, Manchester M4 1AB, UK", city="Manchester"):
    return {"place_id": "p", "name": name, "address": address, "city": city}


def item(title, postcode="M4 6AA", locality="Manchester", status="active", ctype="ltd", number="01234567"):
    return {"title": title, "company_number": number, "company_status": status, "company_type": ctype,
            "date_of_creation": "2019-05-01", "address": {"postal_code": postcode, "locality": locality}}


def test_normalise():
    assert cc.normalise_name("Smith & Sons Roofing Ltd.") == "smith sons roofing"
    assert cc.normalise_name("ACME LIMITED") == "acme"


@pytest.mark.parametrize("addr,district", [
    ("12 High St, Manchester M4 1AB, UK", "M4"),
    ("Unit 3, Wigan WN1 2XY", "WN1"),
    ("1 Road, London EC1A 1BB", "EC1A"),
    ("No postcode here", None),
])
def test_postcode_district(addr, district):
    assert cc.postcode_district(addr) == district


def test_clear_match():
    m = cc.choose_match(lead("Apex Roofing"), [item("APEX ROOFING LTD")])
    assert m.legal_status == "ltd_llp" and m.company_number == "01234567"


def test_match_via_registered_office_town():
    m = cc.choose_match(lead("Apex Roofing"), [item("APEX ROOFING LIMITED", postcode="M60 2AA")])
    assert m.legal_status == "ltd_llp"
    assert "registered office" in m.note


def test_wrong_location_rejected():
    m = cc.choose_match(lead("Apex Roofing"), [item("APEX ROOFING LTD", postcode="BS1 4DJ", locality="Bristol")])
    assert m.legal_status == "unknown"


def test_low_name_score_rejected():
    m = cc.choose_match(lead("Apex Roofing"), [item("SUMMIT ROOFING LTD")])
    assert m.legal_status == "unknown"


def test_generic_subset_name_rejected():
    # token_set_ratio is 100 here, but the only shared words are trade + city.
    m = cc.choose_match(lead("Manchester Roofing"), [item("MANCHESTER ROOFING CONTRACTORS LTD")])
    assert m.legal_status == "unknown"


def test_dissolved_company_is_unknown():
    m = cc.choose_match(lead("Apex Roofing"), [item("APEX ROOFING LTD", status="dissolved")])
    assert m.legal_status == "unknown"
    assert "dissolved" in m.note


def test_disallowed_company_type_is_unknown():
    m = cc.choose_match(lead("Apex Roofing"), [item("APEX ROOFING", ctype="limited-partnership")])
    assert m.legal_status == "unknown"


def test_prefers_active_over_dissolved_namesake():
    m = cc.choose_match(lead("Apex Roofing"), [
        item("APEX ROOFING LTD", status="dissolved", number="1"),
        item("APEX ROOFING LTD", number="2"),
    ])
    assert m.legal_status == "ltd_llp" and m.company_number == "2"


def test_closer_name_wins_tie():
    m = cc.choose_match(lead("Apex Roofing"), [
        item("APEX ROOFING SERVICES LTD", number="1"),
        item("APEX ROOFING LTD", number="2"),
    ])
    assert m.company_number == "2"


def test_genuinely_ambiguous_is_unknown():
    m = cc.choose_match(lead("Apex Roofing"), [
        item("APEX ROOFING LTD", number="1"),
        item("APEX ROOFING LIMITED", number="2"),
    ])
    assert m.legal_status == "unknown" and "ambiguous" in m.note


def test_llp_accepted():
    m = cc.choose_match(lead("Hart Dental"), [item("HART DENTAL LLP", ctype="llp")])
    assert m.legal_status == "ltd_llp" and m.company_type == "llp"


def test_seo_style_places_name():
    m = cc.choose_match(lead("Apex Roofing | Roofers in Manchester"), [item("APEX ROOFING LTD")])
    assert m.legal_status == "ltd_llp"


class FakeCH:
    def __init__(self, results):
        self.results = results
        self.queries = []

    def search(self, q):
        self.queries.append(q)
        return self.results.get(q, [])


def test_run_updates_db_and_csv(conn, tmp_path):
    for pid, name in [("a", "Apex Roofing"), ("b", "Dave's Roofing")]:
        conn.execute("INSERT INTO leads (place_id, name, city, address, created_at) VALUES (?,?,?,?,?)",
                     (pid, name, "Manchester", "12 High St, Manchester M4 1AB, UK", db.now_iso()))
    fake = FakeCH({"Apex Roofing": [item("APEX ROOFING LTD")]})
    res = cc.run(conn, "K", ch=fake)
    assert {l["place_id"]: m.legal_status for l, m in res} == {"a": "ltd_llp", "b": "unknown"}
    rows = {r["place_id"]: dict(r) for r in conn.execute("SELECT * FROM leads")}
    assert rows["a"]["company_number"] == "01234567" and rows["a"]["stage"] == "legal_ok"
    assert rows["b"]["stage"] == "call_or_visit"
    assert cc.write_call_or_visit(conn, tmp_path / "c.csv") == 1
    assert "Dave's Roofing" in (tmp_path / "c.csv").read_text()
    # Already-qualified leads are not checked again.
    assert cc.run(conn, "K", ch=fake) == []


def test_dry_run_leaves_leads_pending(conn):
    conn.execute("INSERT INTO leads (place_id, name, city, address, created_at) VALUES "
                 "('a','Apex Roofing','Manchester','M4 1AB',?)", (db.now_iso(),))
    cc.run(conn, "K", dry_run=True, ch=FakeCH({"Apex Roofing": [item("APEX ROOFING LTD")]}))
    assert conn.execute("SELECT legal_status FROM leads").fetchone()[0] == "pending"


def test_client_backs_off_on_429(monkeypatch):
    from tests.conftest import FakeResp
    sleeps = []
    monkeypatch.setattr(cc.time, "sleep", sleeps.append)

    class S:
        def __init__(self):
            self.n = 0
        def get(self, url, params=None, timeout=None):
            self.n += 1
            return FakeResp(429) if self.n == 1 else FakeResp(200, {"items": [{"title": "X"}]})

    ch = cc.CompaniesHouse("K", session=S(), gap=0)
    assert ch.search("x") == [{"title": "X"}]
    assert 5 in sleeps
