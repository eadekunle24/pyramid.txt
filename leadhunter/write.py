"""Stage 4.6 / 9.5: Claude writes the emails, from collected facts only.

The model writes the subject, the first email body and two follow-ups. Code adds the greeting
and the footer (sender identity + opt-out), so those are always right. Every draft goes through
validate(); a failing draft is regenerated with the problems listed, up to MAX_ATTEMPTS times.
"""
from __future__ import annotations

import csv
import json
import logging
import re
from datetime import date
from pathlib import Path

from leadhunter import db
from leadhunter.enrich import is_template_host, site_domain

log = logging.getLogger("leadhunter.write")

MODEL = "claude-haiku-5-5"
MAX_ATTEMPTS = 3
SMB_ASK = "Want me to put one together?"
AGENCY_ASK = "Want me to send over a few recent concepts?"
OPT_OUT = "If you'd rather not hear from me, just reply 'no thanks' and I won't email again."

URL_RE = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:com|co\.uk|org\.uk|uk|net|org|io|app|dev|site|biz|info)\b", re.I)
NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
BANNED = ["mockup", "mock-up", "mock up", "hope this finds you", "hope this email finds you",
          "revolutionary", "game-changer", "game changer", "cutting-edge", "cutting edge", "skyrocket",
          "supercharge", "synergy", "world-class", "best-in-class", "state-of-the-art", "guaranteed",
          "guarantee", "dominate", "explode", "10x", "unlock", "elevate", "seamless", "leverage"]
AMERICAN = {"optimize": "optimise", "optimization": "optimisation", "color": "colour", "favorite": "favourite",
            "realize": "realise", "customize": "customise", "organization": "organisation", "center": "centre",
            "analyze": "analyse", "behavior": "behaviour"}

AGENCY_OFFER = {
    "what": "white-label website builds for agencies",
    "branding": "built under the agency's branding; the agency keeps the client",
    "pricing": "fixed prices",
    "turnaround": "about a week for a 5-page site",
    "quality": "fast on mobile",
    "handover": "editable handover so the client can update it",
    "trial": "a discounted first homepage as a trial",
}

SYSTEM = """You write short, plain-text cold emails for a UK freelance web designer.

Hard rules:
- Use ONLY the facts in the JSON you are given. Never state, guess or round any fact, figure, name or claim that is not in it. If a fact is missing, do not mention that topic.
- No links, no URLs, no domain names, no email addresses, no images.
- British spelling. Natural and confident. No hype words. Never use an em dash. Never write "mockup" (say "concept").
- Do not write a greeting line or a sign-off or footer: those are added separately.
- Never open with "I hope this finds you well" or similar.

Output exactly this format and nothing else:
SUBJECT: <subject>
EMAIL:
<first email body>
FOLLOWUP1:
<follow-up 1 body>
FOLLOWUP2:
<follow-up 2 body>
"""

SMB_BRIEF = f"""Audience: a small local business. Pitch: a rebuild of their website.
First email: 60 to 90 words. Open with ONE specific, true observation about their website, chosen from "observations", framed as customers they may be losing, never as an insult. If review_strength is "strong", say something like "your reviews are clearly earning you the work". Offer to make a free concept of a new homepage. End with exactly: "{SMB_ASK}"
Subject: short, lowercase, specific to them (for example "quick one about {{business}} site").
Follow-up 1 (sent 3 days later in the same thread): 2 sentences that bump the offer.
Follow-up 2 (8 days later): 2 sentences, a polite close that includes "I'll leave it here"."""

AGENCY_BRIEF = f"""Audience: a small marketing/SEO/social agency that sells websites but may not build them. Pitch: white-label website builds, using "my_offer".
First email: 60 to 90 words. Personalise with ONE real fact from the JSON: the services they sell, or that they are hiring a developer. Mention the offer points briefly and naturally. End with exactly: "{AGENCY_ASK}"
Subject: short, lowercase, specific to them.
Follow-up 1 (3 days later, same thread): 2 sentences that bump the offer.
Follow-up 2 (8 days later): 2 sentences, a polite close that includes "I'll leave it here"."""


# --- facts -------------------------------------------------------------------

def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def smb_facts(lead: dict, f: dict, today: date) -> dict:
    rating, reviews = lead.get("rating"), lead.get("review_count") or 0
    strength = ("strong" if rating is not None and rating >= 4.3 and reviews >= 30 else
                "good" if rating is not None and rating >= 4.0 and reviews >= 10 else None)
    obs = []
    if f.get("viewport") == 0:
        obs.append("the site is not set up for mobile screens, so it is hard to use on a phone")
    if f.get("perf") is not None and f["perf"] < 50:
        obs.append(f"the site scores {f['perf']} out of 100 for speed on mobile in Google's PageSpeed test")
    if f.get("lcp") and f["lcp"] >= 4:
        obs.append(f"the main content takes about {f['lcp']} seconds to appear on a phone")
    if f.get("https") == 0:
        obs.append("the site has no secure padlock (no HTTPS), so some browsers warn visitors")
    if f.get("copyright_year") and today.year - f["copyright_year"] >= 3:
        obs.append(f"the footer still says {f['copyright_year']}, which can make the site look out of date")
    if is_template_host(lead.get("website")):
        obs.append("the site is on a free builder address rather than its own domain")
    if f.get("booking") == 0 and lead.get("niche") in ("beauty salons", "barbers", "restaurants", "dentists"):
        obs.append("there is no way to book online from the site")
    if f.get("seo") is not None and f["seo"] < 80:
        obs.append(f"the site scores {f['seo']} out of 100 on Google's basic SEO checks")
    return _clean({
        "business": lead["name"], "trade": lead.get("niche"), "city": lead.get("city"),
        "google_rating": rating if strength else None, "review_count": reviews if strength else None,
        "review_strength": strength, "observations": obs,
        "site_builder": f.get("builder"), "homepage_summary": f.get("summary"),
    })


def agency_facts(lead: dict, f: dict) -> dict:
    services = json.loads(f.get("services_json") or "[]")
    return _clean({
        "agency": lead["name"], "city": lead.get("city"), "founder_first_name": lead.get("founder_first_name"),
        "services_they_sell": services, "they_sell_websites": bool(f.get("sells_web_design")),
        "hiring_a_web_developer": bool(f.get("hiring_dev")) or None,
        "homepage_summary": f.get("summary"), "my_offer": AGENCY_OFFER,
    })


# --- validation ----------------------------------------------------------------

def words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9'’-]+", text))


def sentences(text: str) -> int:
    return len([s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s])


def allowed_numbers(facts: dict) -> set[str]:
    nums = set(NUMBER_RE.findall(json.dumps(facts)))
    # 4.0 in the facts may be written as 4; 4.5 never becomes 5.
    nums |= {n[:-2] for n in nums if n.endswith(".0")}
    return nums


def validate(draft: dict, facts: dict, audience: str) -> list[str]:
    problems = []
    allowed = allowed_numbers(facts)
    parts = {"subject": draft.get("subject", ""), "email": draft.get("email", ""),
             "followup1": draft.get("followup1", ""), "followup2": draft.get("followup2", "")}
    for name, text in parts.items():
        if not text.strip():
            problems.append(f"{name} is empty")
            continue
        low = text.lower()
        if URL_RE.search(text) or "@" in text:
            problems.append(f"{name} contains a link, domain or email address")
        if "\u2014" in text or " -- " in text:
            problems.append(f"{name} contains an em dash")
        for n in NUMBER_RE.findall(text):
            if n not in allowed:
                problems.append(f"{name} states the figure {n}, which is not in the facts")
        for b in BANNED:
            if b in low:
                problems.append(f"{name} uses the banned phrase '{b}'")
        for us, uk in AMERICAN.items():
            if re.search(rf"\b{us}", low):
                problems.append(f"{name} uses American spelling '{us}' (use '{uk}')")
        if "review" in low and not facts.get("review_strength") and audience == "smb":
            problems.append(f"{name} mentions reviews, but reviews are not a fact we have")
        if re.match(r"\s*(hi|hello|dear|hey)\b", low):
            problems.append(f"{name} includes a greeting; leave greetings out")
    if parts["subject"] != parts["subject"].lower() or words(parts["subject"]) > 9:
        problems.append("subject must be lowercase and under 10 words")
    n = words(parts["email"])
    if n > 110:
        problems.append(f"first email is {n} words; keep it to 60 to 90")
    elif n < 40:
        problems.append(f"first email is only {n} words; aim for 60 to 90")
    ask = AGENCY_ASK if audience == "agency" else SMB_ASK
    if ask.lower() not in parts["email"].lower():
        problems.append(f'first email must end with "{ask}"')
    if audience == "smb" and "concept" not in parts["email"].lower():
        problems.append("first email must offer a free concept of a new homepage")
    for name in ("followup1", "followup2"):
        if sentences(parts[name]) > 3 or words(parts[name]) > 60:
            problems.append(f"{name} must be 2 short sentences")
    if "leave it here" not in parts["followup2"].lower():
        problems.append("followup2 must include \"I'll leave it here\"")
    return problems


def parse(text: str) -> dict:
    m = re.search(r"SUBJECT:\s*(.+?)\s*\nEMAIL:\s*\n(.*?)\nFOLLOWUP1:\s*\n(.*?)\nFOLLOWUP2:\s*\n(.*)", text, re.S)
    if not m:
        return {}
    return {"subject": m.group(1).strip(), "email": m.group(2).strip(),
            "followup1": m.group(3).strip(), "followup2": m.group(4).strip()}


# --- assembly --------------------------------------------------------------------

def greeting(lead: dict) -> str:
    first = lead.get("founder_first_name") if lead.get("audience") == "agency" else None
    return f"Hi {first}," if first else "Hi there,"


def footer(cfg: dict) -> str:
    return f"{cfg['sender_name']}\n{cfg['sender_business']}\n\n{OPT_OUT}"


def assemble(lead: dict, draft: dict, cfg: dict) -> list[tuple[int, str, str]]:
    """[(step, subject, body)] with greeting and footer added by code."""
    subj = draft["subject"].lower()
    out = []
    for step, key in ((1, "email"), (2, "followup1"), (3, "followup2")):
        body = f"{greeting(lead)}\n\n{draft[key].strip()}\n\n{footer(cfg)}"
        out.append((step, subj if step == 1 else f"Re: {subj}", body))
    return out


# --- Claude ------------------------------------------------------------------------

def claude_complete(system: str, user: str) -> str:
    import anthropic
    client = anthropic.Anthropic()  # ANTHROPIC_API_KEY from .env
    resp = client.messages.create(
        model=MODEL, max_tokens=2000, system=system, output_config={"effort": "low"},
        messages=[{"role": "user", "content": user}],
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("model declined")
    return "".join(b.text for b in resp.content if b.type == "text")


def generate(lead: dict, facts: dict, complete=claude_complete) -> tuple[dict | None, list[str]]:
    audience = lead["audience"]
    brief = AGENCY_BRIEF if audience == "agency" else SMB_BRIEF
    user = f"{brief}\n\nFacts (JSON):\n{json.dumps(facts, indent=1)}"
    problems: list[str] = []
    for _ in range(MAX_ATTEMPTS):
        prompt = user if not problems else (user + "\n\nYour last draft was rejected for these reasons; fix all of them:\n- "
                                            + "\n- ".join(problems))
        draft = parse(complete(SYSTEM, prompt))
        problems = validate(draft, facts, audience) if draft else ["output was not in the required format"]
        if not problems:
            return draft, []
    return None, problems


# --- pipeline step -------------------------------------------------------------------

def run(conn, cfg: dict, dry_run: bool = False, complete=claude_complete, today: date | None = None,
        limit: int | None = None):
    today = today or date.today()
    min_tier = cfg.get("min_tier_to_email", "B")
    tiers = ("A",) if min_tier == "A" else ("A", "B")
    sql = (f"SELECT l.*, f.* FROM leads l LEFT JOIN site_facts f USING (place_id) WHERE l.stage = 'scored'"
           f" AND l.tier IN ({','.join('?' * len(tiers))}) ORDER BY l.score DESC")
    if limit:
        sql += f" LIMIT {int(limit)}"
    out = []
    for r in conn.execute(sql, tiers).fetchall():
        lead = dict(r)
        facts = agency_facts(lead, lead) if lead["audience"] == "agency" else smb_facts(lead, lead, today)
        try:
            draft, problems = generate(lead, facts, complete)
        except Exception as e:  # API trouble: leave the lead for the next run
            log.error("writer failed for %s: %s", lead["name"], type(e).__name__)
            out.append((lead, None, [type(e).__name__]))
            continue
        out.append((lead, draft, problems))
        if not draft or dry_run:
            if problems:
                log.warning("no valid draft for %s after %d attempts: %s", lead["name"], MAX_ATTEMPTS, problems)
            continue
        ts = db.now_iso()
        for step, subject, body in assemble(lead, draft, cfg):
            conn.execute(
                "INSERT INTO messages (place_id, audience, step, to_email, subject, body, status, approval, created_at)"
                " VALUES (?,?,?,?,?,?, 'draft', ?, ?)",
                (lead["place_id"], lead["audience"], step, lead["email"], subject, body,
                 "pending" if step == 1 else "auto", ts))
        conn.execute("UPDATE leads SET stage='written', crm_status='Draft' WHERE place_id=?", (lead["place_id"],))
        conn.commit()
    return out


MANUAL_FIELDS = ["audience", "name", "city", "website", "email", "score", "reasons"]


def write_manual_concepts(conn, path: Path) -> int:
    """Tier A leads: build a real concept + Loom by hand for these."""
    rows = conn.execute("SELECT audience, name, city, website, email, score, reasons_json FROM leads"
                        " WHERE tier = 'A' AND stage IN ('scored', 'written') ORDER BY score DESC").fetchall()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(MANUAL_FIELDS)
        for r in rows:
            w.writerow([r["audience"], r["name"], r["city"], r["website"], r["email"], r["score"],
                        "; ".join(json.loads(r["reasons_json"] or "[]"))])
    return len(rows)
