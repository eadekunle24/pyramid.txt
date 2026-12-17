"""Stage 4.2: the legal filter. Match each lead to an active Ltd/LLP on Companies House.

PECR allows cold marketing email to limited companies and LLPs (with sender identity
and an opt-out) but not to sole traders or ordinary partnerships. Anything without a
confident match is `unknown` and is never emailed.
"""
from __future__ import annotations

import csv
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from rapidfuzz import fuzz

log = logging.getLogger("leadhunter.company_check")

CH_SEARCH_URL = "https://api.company-information.service.gov.uk/search/companies"
CH_COMPANY_URL = "https://find-and-update.company-information.service.gov.uk/company/{}"
ALLOWED_TYPES = {
    "ltd", "llp", "plc",
    "private-limited-guarant-nsc", "private-limited-guarant-nsc-limited-exemption",
}
NAME_THRESHOLD = 85
REQUEST_GAP = 0.6          # CH allows 600 requests / 5 min; stay under 2/s
MAX_RETRIES = 5

# Words that say what a business does or where it is, not who it is. A match must share
# at least one word outside this list, so "Manchester Roofing" never matches
# "Manchester Roofing Contractors Ltd" just because one name is a subset of the other.
GENERIC_WORDS = {
    "and", "the", "of", "co", "company", "uk", "gb", "group", "services", "service", "solutions",
    "contractors", "contractor", "specialists", "specialist", "trade", "trades", "local", "pro",
    "professional", "professionals", "experts", "expert", "team", "home", "homes", "property",
    "building", "builders", "builder", "construction", "maintenance", "repairs", "repair",
    "installations", "install", "north", "south", "east", "west", "northwest", "nw", "central",
    "greater", "city", "centre", "center", "roofing", "roofers", "roofer", "roof", "roofs",
    "plumbing", "plumbers", "plumber", "heating", "gas", "boiler", "boilers", "bathrooms",
    "electrical", "electricians", "electrician", "electric", "electrics", "joinery", "joiners",
    "joiner", "carpentry", "carpenter", "carpenters", "landscaping", "landscapers", "landscape",
    "landscapes", "gardens", "garden", "gardening", "beauty", "salon", "salons", "spa", "hair",
    "nails", "nail", "barbers", "barber", "barbershop", "restaurant", "restaurants", "kitchen",
    "bar", "grill", "cafe", "dental", "dentist", "dentists", "practice", "clinic", "care",
    "manchester", "salford", "bolton", "wigan", "stockport", "oldham", "preston", "liverpool",
    "leeds", "lancashire", "yorkshire", "merseyside", "cheshire",
}

_POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})\b", re.I)
_LEGAL_SUFFIX_RE = re.compile(r"\b(ltd|limited|llp|plc)\b")
_SEGMENT_SPLIT_RE = re.compile(r"\s+[|\-\u2013\u2014:]\s+|\s*\|\s*")


# --- normalisation ---------------------------------------------------------

def normalise_name(name: str) -> str:
    s = (name or "").lower().replace("&", " ")
    s = re.sub(r"[^\w\s]", " ", s)
    s = _LEGAL_SUFFIX_RE.sub(" ", s)
    return " ".join(s.split())


def name_variants(name: str) -> list[str]:
    """The full display name, plus its first segment for names like 'ABC Roofing | Roofers Bolton'."""
    variants = [name]
    first = _SEGMENT_SPLIT_RE.split(name, maxsplit=1)[0].strip()
    if first and first != name:
        variants.append(first)
    return variants


def name_score(places_name: str, ch_name: str) -> tuple[float, float]:
    """(token_set_ratio, token_sort_ratio), best over the Places name variants."""
    ch = normalise_name(ch_name)
    best = (0.0, 0.0)
    for v in name_variants(places_name):
        n = normalise_name(v)
        best = max(best, (fuzz.token_set_ratio(n, ch), fuzz.token_sort_ratio(n, ch)))
    return best


def shares_distinctive_word(places_name: str, ch_name: str) -> bool:
    ch_tokens = set(normalise_name(ch_name).split()) - GENERIC_WORDS
    for v in name_variants(places_name):
        if (set(normalise_name(v).split()) - GENERIC_WORDS) & ch_tokens:
            return True
    return False


def postcode_district(address: str | None) -> str | None:
    if not address:
        return None
    matches = _POSTCODE_RE.findall(address.upper())
    return matches[-1][0] if matches else None


def places_towns(address: str | None, city: str | None) -> set[str]:
    """Town names a Places address could belong to: the part before the postcode, and the search city."""
    towns = set()
    if city:
        towns.add(city.strip().lower())
    if address:
        for part in address.split(","):
            if _POSTCODE_RE.search(part.upper()):
                town = _POSTCODE_RE.sub("", part.upper()).strip().lower()
                if town:
                    towns.add(town)
    return towns


# --- matching --------------------------------------------------------------

@dataclass
class Match:
    legal_status: str                  # ltd_llp | unknown
    company_number: str | None = None
    company_name: str | None = None
    company_type: str | None = None
    date_of_creation: str | None = None
    note: str = ""


def location_ok(lead: dict, item: dict) -> tuple[bool, str]:
    addr = item.get("address") or {}
    ch_district = postcode_district(addr.get("postal_code") or item.get("address_snippet"))
    lead_district = postcode_district(lead.get("address"))
    if ch_district and lead_district and ch_district == lead_district:
        return True, f"postcode district {ch_district}"
    locality = (addr.get("locality") or "").strip().lower()
    if locality and locality in places_towns(lead.get("address"), lead.get("city")):
        return True, f"registered office in {locality.title()}"
    return False, ""


def choose_match(lead: dict, items: list[dict]) -> Match:
    """Apply SPEC 4.2 rules to Companies House search results. Conservative: doubt = unknown."""
    candidates = []
    for item in items:
        title = item.get("title") or ""
        set_score, sort_score = name_score(lead["name"], title)
        if set_score < NAME_THRESHOLD or not shares_distinctive_word(lead["name"], title):
            continue
        ok, why = location_ok(lead, item)
        if not ok:
            continue
        candidates.append((set_score, sort_score, item, why))

    if not candidates:
        return Match("unknown", note="no company with matching name and location")

    eligible = [c for c in candidates
                if c[2].get("company_status") == "active" and c[2].get("company_type") in ALLOWED_TYPES]
    if not eligible:
        best = max(candidates, key=lambda c: (c[0], c[1]))[2]
        return Match("unknown", note=f"closest match {best.get('title')} is "
                                     f"{best.get('company_status')}/{best.get('company_type')}")

    eligible.sort(key=lambda c: (c[0], c[1]), reverse=True)
    top = eligible[0]
    rivals = [c for c in eligible[1:]
              if (c[0], c[1]) == (top[0], top[1]) and c[2].get("company_number") != top[2].get("company_number")]
    if rivals:
        names = ", ".join(c[2].get("title", "") for c in [top, *rivals])
        return Match("unknown", note=f"ambiguous: {names}")

    item = top[2]
    return Match(
        "ltd_llp",
        company_number=item.get("company_number"),
        company_name=item.get("title"),
        company_type=item.get("company_type"),
        date_of_creation=item.get("date_of_creation"),
        note=f"name {top[0]:.0f}, {top[3]}",
    )


# --- Companies House client ------------------------------------------------

class CompaniesHouse:
    def __init__(self, api_key: str, session: requests.Session | None = None, gap: float = REQUEST_GAP):
        self.session = session or requests.Session()
        self.session.auth = (api_key, "")
        self.gap = gap
        self._last = 0.0

    def search(self, query: str) -> list[dict]:
        for attempt in range(MAX_RETRIES):
            wait = self.gap - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            resp = self.session.get(CH_SEARCH_URL, params={"q": query, "items_per_page": 20}, timeout=20)
            if resp.status_code == 429 or resp.status_code >= 500:
                backoff = min(2 ** attempt * 5, 120)
                log.warning("Companies House %s, backing off %ss", resp.status_code, backoff)
                time.sleep(backoff)
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Companies House {resp.status_code}: {resp.text[:300]}")
            return resp.json().get("items", [])
        raise RuntimeError("Companies House: gave up after repeated rate limiting / server errors")


def check_lead(ch: CompaniesHouse, lead: dict) -> Match:
    query = name_variants(lead["name"])[-1]   # first segment if the name has one
    return choose_match(lead, ch.search(query))


# --- pipeline step ---------------------------------------------------------

def run(conn, api_key: str, dry_run: bool = False, ch: CompaniesHouse | None = None,
        limit: int | None = None) -> list[tuple[dict, Match]]:
    ch = ch or CompaniesHouse(api_key)
    sql = "SELECT * FROM leads WHERE legal_status = 'pending' ORDER BY created_at"
    if limit:
        sql += f" LIMIT {int(limit)}"
    leads = [dict(r) for r in conn.execute(sql)]
    results = []
    for lead in leads:
        try:
            m = check_lead(ch, lead)
        except RuntimeError as e:
            log.error("%s: %s (left pending)", lead["name"], e)
            continue
        results.append((lead, m))
        if not dry_run:
            conn.execute(
                "UPDATE leads SET legal_status=?, company_number=?, company_name=?, company_type=?,"
                " date_of_creation=?, match_note=?, stage=? WHERE place_id=?",
                (m.legal_status, m.company_number, m.company_name, m.company_type, m.date_of_creation,
                 m.note, "legal_ok" if m.legal_status == "ltd_llp" else "call_or_visit", lead["place_id"]),
            )
            conn.commit()
    return results


CALL_OR_VISIT_FIELDS = ["name", "niche", "city", "address", "phone", "website", "reason"]


def write_call_or_visit(conn, path: Path) -> int:
    """Leads we must not email. Check TPS/CTPS before cold calling any of them."""
    rows = conn.execute(
        "SELECT name, niche, city, address, phone, website, match_note AS reason FROM leads "
        "WHERE stage = 'call_or_visit' ORDER BY city, niche, name"
    ).fetchall()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CALL_OR_VISIT_FIELDS)
        for r in rows:
            w.writerow([r[k] for k in CALL_OR_VISIT_FIELDS])
    return len(rows)
