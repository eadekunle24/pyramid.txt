import json
from datetime import date

import pytest

from leadhunter import write
from tests.conftest import CFG, add_lead

SMB_FACTS = {"business": "Apex Roofing", "trade": "roofers", "city": "Bolton", "google_rating": 4.8, "review_count": 112,
             "review_strength": "strong", "observations": ["the site scores 31 out of 100 for speed on mobile"]}
GOOD_EMAIL = ("I had a look at the Apex Roofing site on my phone and it scores 31 out of 100 for mobile speed, so people "
              "searching for a roofer in Bolton may give up before they find your number. Your reviews are clearly earning "
              "you the work, and the site should be doing the same. I'd be happy to make a free concept of a new homepage "
              "so you can see the difference. Want me to put one together?")
GOOD = {"subject": "quick one about the apex roofing site", "email": GOOD_EMAIL,
        "followup1": "Just bumping this in case it got buried. The free homepage concept offer still stands.",
        "followup2": "I'll leave it here so I'm not cluttering your inbox. If a new site is ever on the list, just reply."}


def test_good_draft_passes():
    assert write.validate(GOOD, SMB_FACTS, "smb") == []


@pytest.mark.parametrize("field,text,problem", [
    ("email", GOOD_EMAIL + " See apexroofing.co.uk", "link"),
    ("email", GOOD_EMAIL.replace("phone and", "phone \u2014 and"), "em dash"),
    ("email", GOOD_EMAIL.replace("31 out of 100", "28 out of 100"), "figure 28"),
    ("email", GOOD_EMAIL.replace("Your reviews", "Your 150 reviews"), "figure 150"),
    ("email", GOOD_EMAIL + " " + GOOD_EMAIL, "words"),
    ("email", GOOD_EMAIL.replace("concept", "mockup"), "mockup"),
    ("email", "I hope this finds you well. " + GOOD_EMAIL, "hope this finds you"),
    ("email", GOOD_EMAIL.replace("Want me to put one together?", "Interested?"), "must end with"),
    ("email", "Hi Dave,\n" + GOOD_EMAIL, "greeting"),
    ("email", GOOD_EMAIL.replace("make a free", "optimize a free concept and make a free"), "American spelling"),
    ("subject", "Quick One About Your Site", "lowercase"),
    ("followup1", "One. Two. Three. Four.", "2 short sentences"),
    ("followup2", "Thanks for reading. Bye.", "leave it here"),
    ("followup1", "Visit https://emanwebdev.netlify.app for examples. Thanks.", "link"),
])
def test_validator_rejects(field, text, problem):
    problems = write.validate(GOOD | {field: text}, SMB_FACTS, "smb")
    assert any(problem in p for p in problems), problems


def test_reviews_not_mentioned_without_the_fact():
    facts = {k: v for k, v in SMB_FACTS.items() if k not in ("google_rating", "review_count", "review_strength")}
    assert any("reviews" in p for p in write.validate(GOOD, facts, "smb"))


def test_rating_written_without_decimal_is_allowed():
    facts = SMB_FACTS | {"google_rating": 4.0}
    draft = GOOD | {"email": GOOD_EMAIL.replace("Your reviews", "A 4 star rating and your reviews")}
    assert not [p for p in write.validate(draft, facts, "smb") if "figure" in p]


def test_agency_ask_and_offer_numbers():
    facts = write.agency_facts({"name": "Bright Spark", "city": "Leeds", "founder_first_name": "Sarah"},
                               {"services_json": json.dumps(["SEO", "PPC"]), "sells_web_design": 1})
    email = ("I saw Bright Spark sells SEO and PPC alongside websites. I build white-label sites under your branding, so "
             "you keep the client, at fixed prices and in about a week for a 5-page site, fast on mobile with an editable "
             "handover. Your first homepage would be discounted as a trial. Want me to send over a few recent concepts?")
    assert write.validate(GOOD | {"email": email}, facts, "agency") == []
    assert any("must end with" in p for p in write.validate(GOOD, facts, "agency"))


def test_smb_facts_only_include_what_is_known():
    f = write.smb_facts({"name": "Apex", "niche": "roofers", "city": "Bolton", "rating": 3.9, "review_count": 4,
                         "website": "https://apex.co.uk"}, {"viewport": 1, "https": 1}, date(2026, 12, 17))
    assert "google_rating" not in f and "review_strength" not in f and "observations" not in f


def test_parse_and_assemble():
    text = "SUBJECT: quick one\nEMAIL:\nBody here.\nFOLLOWUP1:\nBump.\nFOLLOWUP2:\nI'll leave it here."
    d = write.parse(text)
    assert d["followup2"] == "I'll leave it here."
    msgs = write.assemble({"audience": "agency", "founder_first_name": "Sarah"}, d, CFG)
    assert msgs[0][1] == "quick one" and msgs[1][1] == "Re: quick one"
    assert msgs[0][2].startswith("Hi Sarah,\n\nBody here.")
    assert msgs[2][2].endswith(write.OPT_OUT) and "Emmanuel Adekunle\nEman Web Dev" in msgs[0][2]
    assert write.assemble({"audience": "smb"}, d, CFG)[0][2].startswith("Hi there,")


def as_text(d):
    return f"SUBJECT: {d['subject']}\nEMAIL:\n{d['email']}\nFOLLOWUP1:\n{d['followup1']}\nFOLLOWUP2:\n{d['followup2']}"


def test_generate_regenerates_with_feedback():
    prompts = []
    bad = GOOD | {"email": GOOD_EMAIL.replace("phone and", "phone \u2014 and")}
    replies = [as_text(bad), as_text(GOOD)]

    def complete(system, user):
        prompts.append(user)
        return replies.pop(0)

    draft, problems = write.generate({"audience": "smb"}, SMB_FACTS, complete)
    assert draft == GOOD and problems == []
    assert "em dash" in prompts[1]


def test_generate_gives_up_after_three():
    draft, problems = write.generate({"audience": "smb"}, SMB_FACTS, lambda s, u: "nonsense")
    assert draft is None and problems


def test_run_stores_three_messages_pending_approval(conn, tmp_path):
    add_lead(conn, "a", stage="scored", tier="A", score=70, email="info@apex.co.uk", rating=4.8, review_count=112,
             reasons_json='["+25 strong reviews"]')
    conn.execute("INSERT INTO site_facts (place_id, perf, viewport, https) VALUES ('a', 31, 1, 1)")
    conn.commit()
    write.run(conn, CFG, complete=lambda s, u: as_text(GOOD), today=date(2026, 12, 17))
    rows = conn.execute("SELECT step, approval, status, to_email FROM messages ORDER BY step").fetchall()
    assert [tuple(r) for r in rows] == [(1, "pending", "draft", "info@apex.co.uk"), (2, "auto", "draft", "info@apex.co.uk"),
                                        (3, "auto", "draft", "info@apex.co.uk")]
    assert conn.execute("SELECT stage, crm_status FROM leads").fetchone()[:] == ("written", "Draft")
    assert write.write_manual_concepts(conn, tmp_path / "m.csv") == 1


def test_tier_c_not_written(conn):
    add_lead(conn, "c", stage="scored", tier="C", score=20, email="x@c.co.uk")
    assert write.run(conn, CFG, complete=lambda s, u: as_text(GOOD)) == []
