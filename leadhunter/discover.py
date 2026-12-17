"""Stage 4.1: find businesses with Google Places API (Text Search, New)."""
from __future__ import annotations

import calendar
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import requests

from leadhunter import db

log = logging.getLogger("leadhunter.discover")

PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
FIELD_MASK = (
    "places.id,places.displayName,places.formattedAddress,places.websiteUri,"
    "places.nationalPhoneNumber,places.rating,places.userRatingCount,places.businessStatus,"
    "nextPageToken"
)
API_NAME = "places"
MAX_PAGES = 3
TIMEOUT = 20


class CapReached(Exception):
    pass


@dataclass
class DiscoverResult:
    combos: list[str] = field(default_factory=list)
    calls: int = 0
    new: list[dict] = field(default_factory=list)
    skipped_seen: int = 0
    skipped_not_operational: int = 0
    cap_hit: bool = False


def combo_key(niche: str, city: str) -> str:
    return f"{niche}|{city}"


def weekdays_left_in_month(today: date) -> int:
    last = calendar.monthrange(today.year, today.month)[1]
    return sum(1 for d in range(today.day, last + 1) if date(today.year, today.month, d).weekday() < 5) or 1


def daily_call_budget(conn, cap: int, today: date | None = None) -> int:
    """Spread the remaining monthly Places allowance evenly over the weekdays left."""
    today = today or datetime.now(timezone.utc).date()
    remaining = max(cap - db.api_count(conn, API_NAME), 0)
    return math.ceil(remaining / weekdays_left_in_month(today))


def pick_combos(conn, niches: list[str], cities: list[str]) -> list[tuple[str, str]]:
    """All combos, least recently run first (never-run first), stable order otherwise."""
    last = {r["combo"]: r["last_run_at"] for r in conn.execute("SELECT combo, last_run_at FROM runs")}
    combos = [(n, c) for c in cities for n in niches]
    return sorted(combos, key=lambda nc: last.get(combo_key(*nc)) or "")


def _search_page(session: requests.Session, api_key: str, query: str, page_token: str | None) -> dict:
    body = {"textQuery": query, "regionCode": "GB", "languageCode": "en", "pageSize": 20}
    if page_token:
        body["pageToken"] = page_token
    headers = {"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": FIELD_MASK}
    resp = session.post(PLACES_URL, json=body, headers=headers, timeout=TIMEOUT)
    if resp.status_code != 200:
        # Body only: the key is in a header and never logged.
        raise RuntimeError(f"Places API {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def _to_lead(place: dict, niche: str, city: str) -> dict:
    return {
        "place_id": place["id"],
        "name": (place.get("displayName") or {}).get("text", "").strip(),
        "niche": niche,
        "city": city,
        "address": place.get("formattedAddress"),
        "phone": place.get("nationalPhoneNumber"),
        "website": place.get("websiteUri"),
        "rating": place.get("rating"),
        "review_count": place.get("userRatingCount"),
        "business_status": place.get("businessStatus"),
    }


def search_combo(conn, session, api_key: str, niche: str, city: str, cap: int,
                 call_budget: int, result: DiscoverResult) -> None:
    """Fetch up to MAX_PAGES for one combo. Increments api_usage per request; never passes cap."""
    query = f"{niche} in {city}"
    token = None
    for _ in range(MAX_PAGES):
        if result.calls >= call_budget:
            return
        if db.api_count(conn, API_NAME) + 1 > cap:
            result.cap_hit = True
            raise CapReached(f"Places monthly cap of {cap} reached; stopping.")
        # Count before the request so a crash mid-request still counts against the cap.
        db.api_increment(conn, API_NAME)
        result.calls += 1
        data = _search_page(session, api_key, query, token)
        for place in data.get("places", []):
            if place.get("businessStatus") != "OPERATIONAL":
                result.skipped_not_operational += 1
                continue
            if db.is_seen(conn, place["id"]) or any(l["place_id"] == place["id"] for l in result.new):
                result.skipped_seen += 1
                continue
            result.new.append(_to_lead(place, niche, city))
        token = data.get("nextPageToken")
        if not token:
            return


def store(conn, leads: list[dict], combos: list[str]) -> None:
    ts = db.now_iso()
    for lead in leads:
        conn.execute(
            "INSERT OR IGNORE INTO leads (place_id, name, niche, city, address, phone, website, rating,"
            " review_count, business_status, created_at) VALUES (:place_id, :name, :niche, :city,"
            " :address, :phone, :website, :rating, :review_count, :business_status, :created_at)",
            {**lead, "created_at": ts},
        )
        conn.execute("INSERT OR IGNORE INTO seen_places (place_id, first_seen) VALUES (?, ?)",
                     (lead["place_id"], ts))
    for combo in combos:
        conn.execute("INSERT INTO runs (combo, last_run_at) VALUES (?, ?) "
                     "ON CONFLICT(combo) DO UPDATE SET last_run_at = excluded.last_run_at", (combo, ts))
    conn.commit()


def run(conn, cfg: dict, api_key: str, niche: str | None = None, city: str | None = None,
        dry_run: bool = False, session: requests.Session | None = None) -> DiscoverResult:
    session = session or requests.Session()
    cap = int(cfg["places_monthly_cap"])
    result = DiscoverResult()

    if niche or city:
        combos = [(niche or n, city or c)
                  for n in ([niche] if niche else cfg["niches"])
                  for c in ([city] if city else cfg["cities"])]
        budget = MAX_PAGES * len(combos)
    else:
        combos = pick_combos(conn, cfg["niches"], cfg["cities"])
        budget = daily_call_budget(conn, cap)
    log.info("Places budget this run: %d calls (%d/%d used this month)",
             budget, db.api_count(conn, API_NAME), cap)

    try:
        for n, c in combos:
            if result.calls >= budget:
                break
            search_combo(conn, session, api_key, n, c, cap, budget, result)
            result.combos.append(combo_key(n, c))
    except CapReached as e:
        log.warning(str(e))

    if not dry_run:
        store(conn, result.new, result.combos)
        purged = db.purge_stale_leads(conn)
        if purged:
            log.info("Retention: deleted %d uncontacted leads older than 30 days", purged)
    return result
