import asyncio
import json

import pytest

from leadhunter import enrich
from tests.conftest import CFG, add_lead

# --- M2: email extractor, 10 tricky HTML samples ------------------------------

def cf(email, key=0x42):
    return f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in email)


SAMPLES = [
    # 1 mailto with subject and URL-encoding
    ('<a href="mailto:info%40apexroofing.co.uk?subject=Quote">Email us</a>', "apexroofing.co.uk", "info@apexroofing.co.uk"),
    # 2 [at] / [dot] obfuscation in text
    ("<p>Write to sarah [at] apexroofing [dot] co [dot] uk</p>", "apexroofing.co.uk", "sarah@apexroofing.co.uk"),
    # 3 (at) obfuscation with spaces, plus a junk sentry address in a script
    ('<script>Sentry.init({dsn:"https://abc123@o1.ingest.sentry.io/1"})</script><p>hello (at) apexroofing.co.uk</p>',
     "apexroofing.co.uk", "hello@apexroofing.co.uk"),
    # 4 retina image filename that looks like an email
    ('<img src="logo@2x.png"><p>Contact: enquiries@apexroofing.co.uk</p>', "apexroofing.co.uk", "enquiries@apexroofing.co.uk"),
    # 5 Wix junk addresses only, plus the real one in the footer
    ('<p>abc@sentry.wixpress.com</p><footer>bookings@kersalkitchen.co.uk</footer>', "kersalkitchen.co.uk",
     "bookings@kersalkitchen.co.uk"),
    # 6 Cloudflare email protection
    (f'<a href="/cdn-cgi/l/email-protection#{cf("mark@lunevalley.co.uk")}">[email&#160;protected]</a>', "lunevalley.co.uk",
     "mark@lunevalley.co.uk"),
    # 7 HTML entities for @ and .
    ("<p>office&#64;stockportsparks&#46;co&#46;uk</p>", "stockportsparks.co.uk", "office@stockportsparks.co.uk"),
    # 8 own-domain named person beats gmail and info@
    ("<p>info@ashworth.co.uk | dave.ashworth@gmail.com | dave@ashworth.co.uk</p>", "ashworth.co.uk", "dave@ashworth.co.uk"),
    # 9 placeholder addresses in a form and an example.com address
    ('<input placeholder="your@email.com"><p>name@example.com</p><a href="mailto:team@fadelab.co.uk">x</a>',
     "fadelab.co.uk", "team@fadelab.co.uk"),
    # 10 JSON-LD only, noreply ignored, uppercase normalised
    ('<script type="application/ld+json">{"email":"HELLO@BrightSide.co.uk"}</script><p>noreply@brightside.co.uk</p>',
     "brightside.co.uk", "hello@brightside.co.uk"),
]


@pytest.mark.parametrize("html,domain,best", SAMPLES)
def test_extractor_samples(html, domain, best):
    ranked = enrich.rank_emails(enrich.extract_emails(html), domain)
    assert ranked and ranked[0] == best


def test_no_junk_survives():
    html = " ".join(h for h, _, _ in SAMPLES)
    ranked = enrich.rank_emails(enrich.extract_emails(html), "x.co.uk")
    for junk in ("logo@2x.png", "abc@sentry.wixpress.com", "your@email.com", "name@example.com", "noreply@brightside.co.uk"):
        assert junk not in ranked
    assert not any("sentry" in e for e in ranked)


def test_rank_order():
    ranked = enrich.rank_emails(["accounts@a.co.uk", "info@a.co.uk", "jo@a.co.uk", "x@gmail.com"], "a.co.uk")
    assert ranked == ["jo@a.co.uk", "info@a.co.uk", "accounts@a.co.uk", "x@gmail.com"]


# --- page facts -----------------------------------------------------------------

def test_page_facts():
    html = ('<html><head><meta name="generator" content="Wix.com Website Builder"></head><body>'
            '<h1>Menu</h1><h2>Family roofers in Bolton</h2><p>We have fixed roofs across Greater Manchester for thirty years.</p>'
            '<form><textarea></textarea></form><a href="https://www.fresha.com/x">Book now</a>'
            '<footer>© 2014 - 2019 Apex Roofing</footer></body></html>')
    f = enrich.page_facts(html, "http://apex.co.uk/")
    assert f["https"] is False and f["viewport"] is False
    assert f["builder"] == "Wix" and f["copyright_year"] == 2019
    assert f["contact_form"] and f["booking"]
    assert f["summary"].startswith("Family roofers in Bolton - We have fixed roofs")


def test_builder_markers_and_template_host():
    assert enrich.detect_builder('<link href="/wp-content/themes/x.css">') == "WordPress"
    assert enrich.detect_builder("<img src='https://img1.wsimg.com/a.png'>") == "GoDaddy"
    assert enrich.detect_builder("<p>hi</p>") is None
    assert enrich.is_template_host("https://kersal.wixsite.com/home")
    assert not enrich.is_template_host("https://kersalkitchen.co.uk")


def test_copyright_ignores_future_and_unrelated_years():
    assert enrich.copyright_year("<footer>Copyright 2031</footer>", now_year=2026) is None
    assert enrich.copyright_year("<p>Established 1998</p><footer>(c) 2021 Apex</footer>", now_year=2026) == 2021


# --- agency facts -----------------------------------------------------------------

HOME = ('<nav><a href="/services">Services</a><a href="/team">Team</a><a href="/careers">Careers</a>'
        '<a href="/work">Work</a></nav><h1>Bright Spark</h1><p>SEO, PPC and web design for ambitious brands.</p>'
        '<a href="https://www.linkedin.com/company/bright-spark-marketing/">LinkedIn</a>')
TEAM = ("<h3>Sarah Spark</h3><p>Founder and MD</p><h3>Tom Lee</h3><p>Account Manager</p>"
        "<h3>Ana Silva</h3><p>Social Media Executive</p>")
CAREERS = "<p>We're hiring a freelance web developer to help with client builds.</p>"
WORK = '<a href="https://client-one.co.uk">Client one</a><a href="https://twitter.com/x">t</a>'


def test_agency_facts():
    a = enrich.agency_facts({"home": ("https://bs.co.uk/", HOME), "team": ("https://bs.co.uk/team", TEAM),
                             "careers": ("https://bs.co.uk/careers", CAREERS)})
    assert a["sells_web_design"] and set(a["services"]) >= {"SEO", "PPC"}
    assert not a["inhouse_dev"] and a["hiring_dev"]
    assert a["team_size"] == 3
    assert a["team_titles"][0]["name"] == "Sarah Spark"


def test_inhouse_dev_detected():
    a = enrich.agency_facts({"home": ("u", "<p>web design</p>"), "team": ("u", "<h3>Joe Bloggs</h3><p>Lead Developer</p>")})
    assert a["inhouse_dev"]


def test_portfolio_links_skip_social_and_own():
    assert enrich.portfolio_links(WORK + '<a href="/about">a</a>', "https://bs.co.uk/work") == ["https://client-one.co.uk/"]


def test_pick_founder_prefers_titled_director():
    directors = [{"first": "Tom", "last": "Lee"}, {"first": "Sarah", "last": "Spark"}, {"first": "X", "last": "Y"}]
    assert enrich.pick_founder(directors, [{"name": "Sarah Spark", "title": "Founder"}])["first"] == "Sarah"


# --- the whole step, with a fake fetcher --------------------------------------------

class FakeFetcher:
    def __init__(self, pages):
        self.pages, self.got = pages, []

    async def get(self, url):
        self.got.append(url)
        html = self.pages.get(url.rstrip("/")) or self.pages.get(url)
        return enrich.Page(url, url, html) if html is not None else None


def test_smb_enrich_fetches_at_most_four_pages_and_stores(conn):
    add_lead(conn, "a", website="https://apex.co.uk")
    add_lead(conn, "b", name="No Site Roofing", website=None)
    add_lead(conn, "c", name="Quiet Roofing", website="https://quiet.co.uk")
    f = FakeFetcher({"https://apex.co.uk": '<meta name="viewport"><a href="/get-in-touch">Contact us</a>',
                     "https://apex.co.uk/get-in-touch": "<p>info@apex.co.uk</p>",
                     "https://quiet.co.uk": "<p>Nothing here</p>"})
    out = dict((l["place_id"], o) for l, o in enrich.run(conn, CFG, fetcher=f))
    assert out == {"a": "email info@apex.co.uk", "b": "no website", "c": "no email found"}
    assert len([u for u in f.got if "apex" in u]) <= 4
    rows = {r["place_id"]: dict(r) for r in conn.execute("SELECT * FROM leads")}
    assert rows["a"]["stage"] == "enriched" and rows["a"]["email"] == "info@apex.co.uk"
    assert rows["b"]["stage"] == "call_or_visit" and rows["b"]["drop_reason"] == "no_website"
    assert rows["c"]["drop_reason"] == "no_email"
    assert conn.execute("SELECT viewport FROM site_facts WHERE place_id='a'").fetchone()[0] == 1


def test_agency_enrich_too_big_and_founder_from_team_page(conn):
    directors = [{"first": "Tom", "last": "Lee"}, {"first": "Sarah", "last": "Spark"}, {"first": "Al", "last": "Bee"}]
    add_lead(conn, "g", name="Bright Spark", audience="agency", website="https://bs.co.uk",
             directors_json=json.dumps(directors), founder_first_name="Tom", match_note="name 100")
    add_lead(conn, "h", name="Huge Agency", audience="agency", website="https://huge.co.uk")
    pages = {"https://bs.co.uk": HOME, "https://bs.co.uk/team": TEAM + "<p>hello@bs.co.uk</p>",
             "https://bs.co.uk/careers": CAREERS, "https://bs.co.uk/work": WORK, "https://client-one.co.uk": "<p>wix.com website builder</p>",
             "https://huge.co.uk": '<a href="/about">About</a><p>info@huge.co.uk</p>',
             "https://huge.co.uk/about": "<p>A team of 120 people</p>"}
    out = dict((l["place_id"], o) for l, o in enrich.run(conn, CFG, fetcher=FakeFetcher(pages)))
    assert out["h"].startswith("excluded")
    g = dict(conn.execute("SELECT * FROM leads WHERE place_id='g'").fetchone())
    assert g["founder_first_name"] == "Sarah" and g["stage"] == "enriched"
    f = dict(conn.execute("SELECT * FROM site_facts WHERE place_id='g'").fetchone())
    assert json.loads(f["portfolio_builders_json"])[0]["builder"] == "Wix"
    assert f["linkedin_url"].startswith("https://www.linkedin.com/company/")


def test_unmatched_agency_gets_facts_but_stays_linkedin_only(conn):
    add_lead(conn, "s", name="Kat Moss Socials", audience="agency", stage="linkedin_only", legal_status="unknown",
             drop_reason="not_ltd", website="https://kms.co.uk")
    enrich.run(conn, CFG, fetcher=FakeFetcher({"https://kms.co.uk": "<p>social media and web design. kat@kms.co.uk</p>"}))
    assert conn.execute("SELECT stage FROM leads").fetchone()[0] == "linkedin_only"
    assert conn.execute("SELECT sells_web_design FROM site_facts").fetchone()[0] == 1
