"""Stage 4.5 / 9.4: deterministic, transparent scoring. Every point comes with a reason."""
from __future__ import annotations

import json
import re
from datetime import date, datetime

from leadhunter import db
from leadhunter.company_check import normalise_name
from leadhunter.enrich import is_template_host, site_domain

# Big UK names that turn up in local searches; never pitch a rebuild to these.
NATIONAL_BRANDS = {
    "british gas", "checkatrade", "pimlico plumbers", "dyno rod", "homeserve", "mr electric",
    "kwik fit", "toni guy", "toni and guy", "rush hair", "supercuts", "headmasters", "ruffians",
    "mydentist", "my dentist", "bupa dental", "portman dental", "smile direct",
    "nando s", "nandos", "pizza express", "wagamama", "zizzi", "prezzo", "bella italia", "frankie benny s",
    "mcdonald s", "kfc", "burger king", "subway", "greggs", "starbucks", "tgi fridays",
    "wetherspoon", "jd wetherspoon", "harvester", "toby carvery", "miller carter", "turtle bay",
    "anglian home improvements", "everest windows", "safestyle", "green thumb", "trugreen",
    "specsavers",
}
TIERS = (("A", 60), ("B", 40), ("C", 0))
TEMPLATE_BUILDERS = {"Wix", "Squarespace", "GoDaddy", "Weebly"}


def tier_for(score: int) -> str:
    return next(t for t, floor in TIERS if score >= floor)


def chain_names(conn) -> set[str]:
    """Normalised names that appear 3+ times across all leads (same audience or not)."""
    rows = conn.execute("SELECT name FROM leads").fetchall()
    counts: dict[str, int] = {}
    for r in rows:
        n = normalise_name(r["name"])
        counts[n] = counts.get(n, 0) + 1
    return {n for n, c in counts.items() if c >= 3}


def is_chain(name: str, chains: set[str]) -> bool:
    n = normalise_name(name)
    if n in chains:
        return True
    return any(n == b or n.startswith(b + " ") for b in NATIONAL_BRANDS)


def _months_since(iso_date: str | None, today: date) -> float | None:
    try:
        d = datetime.strptime(iso_date[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    return (today - d).days / 30.44


def score_smb(lead: dict, f: dict, today: date) -> tuple[int, list[str], str | None]:
    """Returns (score, reasons, exclusion reason or None)."""
    s, why = 0, []
    rating, reviews = lead.get("rating"), lead.get("review_count") or 0

    def add(points: int, reason: str):
        nonlocal s
        s += points
        why.append(f"{points:+d} {reason}")

    if rating is not None and rating >= 4.3 and reviews >= 30:
        add(25, f"strong reviews ({rating:.1f} from {reviews})")
    elif rating is not None and rating >= 4.0 and reviews >= 10:
        add(10, f"good reviews ({rating:.1f} from {reviews})")
    if f.get("perf") is not None and f["perf"] < 50:
        add(15, f"slow on mobile (performance {f['perf']})")
    if f.get("seo") is not None and f["seo"] < 80:
        add(10, f"weak SEO basics (SEO score {f['seo']})")
    if f.get("viewport") == 0:
        add(15, "not mobile friendly (no viewport tag)")
    if f.get("copyright_year") and today.year - f["copyright_year"] >= 3:
        add(10, f"site looks unmaintained (copyright {f['copyright_year']})")
    if f.get("https") == 0:
        add(10, "no HTTPS")
    if is_template_host(lead.get("website")):
        add(10, f"free builder subdomain ({site_domain(lead.get('website'))})")
    elif f.get("builder") in TEMPLATE_BUILDERS:
        add(10, f"template builder ({f['builder']})")
    months = _months_since(lead.get("date_of_creation"), today)
    if months is not None and months <= 12:
        add(15, f"new company (incorporated {lead['date_of_creation']})")
    email = lead.get("email") or ""
    if email and site_domain("http://" + email.split("@")[-1]) == site_domain(lead.get("website")):
        add(5, "email on own domain")
    if rating is not None and rating < 3.5:
        add(-20, f"poor rating ({rating:.1f})")
    if f.get("audit_status") == "audit_failed":
        why.append("(PageSpeed audit failed; speed not scored)")
    return s, why, None


def score_agency(lead: dict, f: dict, today: date) -> tuple[int, list[str], str | None]:
    s, why = 0, []
    services = json.loads(f.get("services_json") or "[]")
    builders = json.loads(f.get("portfolio_builders_json") or "[]")

    def add(points: int, reason: str):
        nonlocal s
        s += points
        why.append(f"{points:+d} {reason}")

    if f.get("inhouse_dev"):
        return 0, ["has an in-house developer"], "inhouse_dev"
    sells_web = bool(f.get("sells_web_design"))
    if sells_web and not services:
        return 0, ["pure web design/dev agency (competitor)"], "competitor"
    if sells_web:
        add(40, "sells web design with no in-house developer")
    else:
        add(-20, "doesn't sell web design (lower priority)")
    if f.get("hiring_dev"):
        add(25, "hiring a web developer")
    if f.get("team_size") and 1 <= f["team_size"] <= 10:
        add(15, f"small team (about {f['team_size']})")
    template_sites = [b for b in builders if b.get("builder") in TEMPLATE_BUILDERS]
    if template_sites:
        add(10, f"portfolio sites on {', '.join(sorted({b['builder'] for b in template_sites}))}")
    if {"SEO", "PPC"} & set(services):
        add(10, f"sells {' and '.join(sorted({'SEO', 'PPC'} & set(services)))} (results depend on site quality)")
    return s, why, None


def run(conn, today: date | None = None, dry_run: bool = False) -> list[tuple[dict, int, str, list[str]]]:
    today = today or date.today()
    chains = chain_names(conn)
    rows = conn.execute(
        "SELECT l.*, f.https, f.viewport, f.copyright_year, f.builder, f.perf, f.seo, f.audit_status,"
        " f.sells_web_design, f.services_json, f.inhouse_dev, f.hiring_dev, f.team_size,"
        " f.portfolio_builders_json FROM leads l LEFT JOIN site_facts f USING (place_id)"
        " WHERE l.score IS NULL AND (l.stage IN ('audited', 'enriched')"
        "   OR (l.audience = 'agency' AND l.stage = 'linkedin_only' AND f.place_id IS NOT NULL))"
    ).fetchall()
    out = []
    for r in rows:
        lead = dict(r)
        if is_chain(lead["name"], chains):
            score, why, excl = 0, ["looks like a chain or national brand"], "chain"
        elif lead["audience"] == "agency":
            score, why, excl = score_agency(lead, lead, today)
        else:
            score, why, excl = score_smb(lead, lead, today)
        score = max(0, min(100, score))
        tier = "X" if excl else tier_for(score)
        out.append((lead, score, tier, why))
        if dry_run:
            continue
        stage = lead["stage"]
        if stage != "linkedin_only":
            stage = "excluded" if excl else ("tier_c" if tier == "C" else "scored")
        conn.execute("UPDATE leads SET score=?, tier=?, reasons_json=?, stage=?, drop_reason=COALESCE(?, drop_reason)"
                     " WHERE place_id=?",
                     (score, tier, json.dumps(why), stage, excl or ("tier_c" if tier == "C" and stage == "tier_c" else None),
                      lead["place_id"]))
    conn.commit()
    return out
