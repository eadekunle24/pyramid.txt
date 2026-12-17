import json

import pytest

from leadhunter import company_check as cc
from leadhunter import db


def lead(name, address="12 High St, Manchester M4 1AB, UK", city="Manchester", audience="smb"):
    return {"place_id": "p", "name": name, "address": address, "city": city, "audience": audience}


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
    def __init__(self, results, officers=None):
        self.results = results
        self.officer_data = officers or {}
        self.queries = []

    def search(self, q):
        self.queries.append(q)
        return self.results.get(q, [])

    def officers(self, number):
        return self.officer_data.get(number, [])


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


# --- agency audience ---------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("SMITH, Sarah Jane", ("Sarah", "Smith")),
    ("O'NEILL, Dr Patrick", ("Patrick", "O'neill")),
    ("SMITH-JONES, mary-ann", ("Mary-Ann", "Smith-Jones")),
    ("VAN DER BERG, Pieter", ("Pieter", "Van Der Berg")),
    ("Sarah Smith", ("Sarah", "Smith")),
])
def test_parse_officer_name(raw, expected):
    assert cc.parse_officer_name(raw) == expected


def test_active_directors_filters_and_orders():
    officers = [
        {"name": "LATE, Laura", "officer_role": "director", "appointed_on": "2022-01-01"},
        {"name": "GONE, Gary", "officer_role": "director", "appointed_on": "2015-01-01", "resigned_on": "2020-01-01"},
        {"name": "SEC, Sam", "officer_role": "secretary", "appointed_on": "2015-01-01"},
        {"name": "HOLDCO LTD", "officer_role": "corporate-director", "appointed_on": "2015-01-01"},
        {"name": "FOUNDER, Fiona", "officer_role": "director", "appointed_on": "2016-03-01"},
    ]
    assert [d["first"] for d in cc.active_directors(officers)] == ["Fiona", "Laura"]


def test_agency_generic_words_block_false_match():
    m = cc.choose_match(lead("Manchester Digital Marketing", audience="agency"),
                        [item("MANCHESTER DIGITAL MARKETING AGENCY LTD")])
    assert m.legal_status == "unknown"


def test_agency_run_adds_founder_and_unmatched_go_to_linkedin(conn, tmp_path):
    for pid, name in [("a", "Bright Spark Marketing"), ("b", "Jo Bloggs Social")]:
        conn.execute("INSERT INTO leads (place_id, audience, name, city, address, created_at) VALUES (?,?,?,?,?,?)",
                     (pid, "agency", name, "Manchester", "1 King St, Manchester M2 4AA, UK", db.now_iso()))
    fake = FakeCH(
        {"Bright Spark Marketing": [item("BRIGHT SPARK MARKETING LTD", postcode="M2 6AA", number="09999999")]},
        {"09999999": [{"name": "SPARK, Sarah", "officer_role": "director", "appointed_on": "2018-01-01"},
                      {"name": "SPARK, Tom", "officer_role": "director", "appointed_on": "2021-01-01"}]},
    )
    cc.run(conn, "K", ch=fake)
    rows = {r["place_id"]: dict(r) for r in conn.execute("SELECT * FROM leads")}
    assert rows["a"]["founder_first_name"] == "Sarah" and rows["a"]["founder_last_name"] == "Spark"
    assert len(json.loads(rows["a"]["directors_json"])) == 2
    assert rows["b"]["stage"] == "linkedin_only"
    # call_or_visit.csv is the SMB list only
    assert cc.write_call_or_visit(conn, tmp_path / "c.csv") == 0


def test_three_directors_flagged_for_team_page_check():
    m = cc.Match("ltd_llp", company_number="1", note="name 100")
    fake = FakeCH({}, {"1": [{"name": f"D{i}, Name{i}", "officer_role": "director",
                              "appointed_on": f"201{i}-01-01"} for i in range(3)]})
    cc.add_founder(fake, m)
    assert m.founder_first_name == "Name0" and "team page" in m.note


def test_smb_leads_do_not_call_officers(conn):
    conn.execute("INSERT INTO leads (place_id, name, city, address, created_at) VALUES "
                 "('a','Apex Roofing','Manchester','M4 1AB',?)", (db.now_iso(),))

    class NoOfficers(FakeCH):
        def officers(self, number):
            raise AssertionError("officers called for smb lead")

    cc.run(conn, "K", ch=NoOfficers({"Apex Roofing": [item("APEX ROOFING LTD")]}))


def test_client_officers_404_is_empty():
    from tests.conftest import FakeResp

    class S:
        def get(self, url, params=None, timeout=None):
            assert url.endswith("/company/123/officers")
            return FakeResp(404)

    assert cc.CompaniesHouse("K", session=S(), gap=0).officers("123") == []
