"""Stage 4.3 / 9.3: crawl each lead's website for an email address and site facts.

Pure functions (extract_emails, rank_emails, page_facts, agency_facts) do the work and are
unit-tested; the Fetcher does polite HTTP (robots.txt, timeouts, honest User-Agent).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from leadhunter import db

log = logging.getLogger("leadhunter.enrich")

TIMEOUT = 10
SMB_MAX_PAGES = 4
AGENCY_MAX_PAGES = 6
SMB_PATHS = ["/contact", "/contact-us", "/about", "/about-us"]

# --- emails ----------------------------------------------------------------

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")
_AT_RE = re.compile(r"\s*[\[\(\{<]\s*at\s*[\]\)\}>]\s*|\s+at\s+(?=[\w-]+\s*[\[\(\{<]\s*dot)", re.I)
_DOT_RE = re.compile(r"\s*[\[\(\{<]\s*dot\s*[\]\)\}>]\s*", re.I)
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".bmp", ".ico", ".css", ".js")
JUNK_PARTS = ("sentry", "wixpress", "example.com", "example.org", "example.co.uk", "noreply", "no-reply",
              "donotreply", "do-not-reply", "godaddy", "domain.com", "yourdomain", "yourcompany",
              "yoursite", "mysite", "sitename", "email.com", "test.com", "wix.com", "squarespace.com",
              "@sentry", "mailer-daemon", "postmaster@", "abuse@", "privacy@", "gdpr@", "dpo@",
              "webmaster@", "hostmaster@", "@w3.org", "@schema.org")
PLACEHOLDER_LOCALS = {"name", "your", "yourname", "your.name", "firstname", "first.last", "firstname.lastname",
                      "user", "username", "email", "you", "someone", "john.doe", "jane.doe", "johndoe",
                      "test", "xxx", "address", "me"}
GENERIC_PREFERRED = {"info", "hello", "enquiries", "enquiry", "contact", "hi", "mail", "office",
                     "bookings", "booking", "reception", "studio", "team", "sales", "admin"}
ROLE_LOCALS = GENERIC_PREFERRED | {"accounts", "jobs", "careers", "support", "help", "billing", "invoices",
                                   "marketing", "press", "media", "hr", "recruitment", "service", "orders",
                                   "web", "website", "design", "general", "quotes", "estimates", "work"}


def _decode_cfemail(hexstr: str) -> str | None:
    """Cloudflare email protection: first byte is the XOR key."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return None


def deobfuscate(text: str) -> str:
    return _DOT_RE.sub(".", _AT_RE.sub("@", text))


def extract_emails(html: str) -> list[str]:
    """Every plausible address on a page: mailto links, visible text, JSON-LD, Cloudflare-protected
    addresses and simple [at]/(dot) obfuscation. Lower-cased, unique, in page order."""
    soup = BeautifulSoup(html or "", "html.parser")
    found: list[str] = []

    def add(raw: str) -> None:
        for m in EMAIL_RE.findall(raw or ""):
            e = m.strip(".'").lower()
            if e not in found:
                found.append(e)

    for a in soup.select("a[href]"):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            add(unquote(href[7:].split("?", 1)[0]))
        if "/cdn-cgi/l/email-protection#" in href:
            add(_decode_cfemail(href.rsplit("#", 1)[1]) or "")
    for el in soup.select("[data-cfemail]"):
        add(_decode_cfemail(el["data-cfemail"]) or "")
    for s in soup.select('script[type="application/ld+json"]'):
        add(s.get_text())
    for s in soup(["script", "style", "noscript", "template"]):
        s.decompose()
    add(deobfuscate(soup.get_text(" ")))
    return found


def is_junk(email: str) -> bool:
    local, _, domain = email.partition("@")
    if not local or not domain or email.endswith(IMAGE_EXT):
        return True
    if any(p in email for p in JUNK_PARTS):
        return True
    if local in PLACEHOLDER_LOCALS or re.fullmatch(r"[0-9a-f]{16,}", local):  # hashes (e.g. sentry keys)
        return True
    if re.search(r"\d+x\d*$", local) or re.search(r"@\d+x\.", email):  # logo@2x.png style
        return True
    return False


def site_domain(url: str | None) -> str:
    host = (urlparse(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _same_org(email_domain: str, domain: str) -> bool:
    return bool(domain) and (email_domain == domain or email_domain.endswith("." + domain)
                             or domain.endswith("." + email_domain))


def email_rank(email: str, domain: str) -> tuple[int, int]:
    """Lower sorts first. Own domain beats any other; then named person > info/hello/enquiries > others."""
    local, _, dom = email.partition("@")
    own = 0 if _same_org(dom, domain) else 1
    base = local.split("+", 1)[0]
    if base in ROLE_LOCALS:
        kind = 1 if base in GENERIC_PREFERRED else 2
    elif re.fullmatch(r"[a-z]+(?:[._-][a-z]+)?", base):
        kind = 0  # looks like a person: sarah, sarah.jones, s.jones
    else:
        kind = 2
    return own, kind


def rank_emails(emails: list[str], domain: str) -> list[str]:
    clean = [e for e in dict.fromkeys(emails) if not is_junk(e)]
    return sorted(clean, key=lambda e: email_rank(e, domain))


# --- page facts ------------------------------------------------------------

TEMPLATE_HOSTS = ("wixsite.com", "squarespace.com", "godaddysites.com", "weebly.com", "wordpress.com",
                  "business.site", "jimdosite.com", "site123.me", "webnode.page", "webnode.co.uk",
                  "yolasite.com", "square.site", "carrd.co", "mystrikingly.com", "ueniweb.com", "wix.com",
                  "blogspot.com", "github.io", "netlify.app", "vercel.app", "webflow.io", "hostinger.site")
BUILDER_MARKERS = [  # (builder, needles in lower-cased html)
    ("Wix", ("static.wixstatic.com", "wix.com website builder", "x-wix-", "_wixcssimports", "wixsite.com")),
    ("Squarespace", ("squarespace.com", "static1.squarespace", "squarespace-cdn")),
    ("GoDaddy", ("img1.wsimg.com", "godaddy website builder", "godaddysites.com", "gdwebsites")),
    ("Weebly", ("weebly.com", "editmysite.com")),
    ("WordPress", ("wp-content/", "wp-includes/", "wordpress")),
    ("Shopify", ("cdn.shopify.com",)),
    ("Webflow", ("webflow.com", "webflow.io")),
]
BOOKING_NEEDLES = ("book now", "book online", "book an appointment", "book a table", "book your",
                   "online booking", "fresha.com", "treatwell", "booksy", "setmore", "calendly", "opentable",
                   "resdiary", "acuityscheduling", "simplybook", "timely.com", "gettimely", "phorest",
                   "square.site/book", "squareup.com/appointments", "dentr", "dentally", "zocdoc", "bookings.")
_COPYRIGHT_RE = re.compile(r"(?:©|&copy;|\(c\)|copyright)\s*(?:[^\d\n]{0,40}?)((?:19|20)\d{2})(?:\s*[-–—/]\s*((?:19|20)\d{2}))?",
                           re.I)


def detect_builder(html: str, url: str | None = None) -> str | None:
    soup = BeautifulSoup(html or "", "html.parser")
    gen = soup.find("meta", attrs={"name": re.compile("^generator$", re.I)})
    if gen and gen.get("content"):
        g = gen["content"].lower()
        for name, _ in BUILDER_MARKERS:
            if name.lower() in g:
                return name
    host = site_domain(url)
    low = (html or "").lower()
    for name, needles in BUILDER_MARKERS:
        if any(n in host for n in needles) or any(n in low for n in needles):
            return name
    return None


def copyright_year(html: str, now_year: int | None = None) -> int | None:
    now_year = now_year or datetime.now().year
    soup = BeautifulSoup(html or "", "html.parser")
    for s in soup(["script", "style", "noscript"]):
        s.decompose()
    footer = soup.find("footer")
    texts = [footer.get_text(" ")] if footer else []
    texts.append(soup.get_text(" "))
    for text in texts:
        years = []
        for m in _COPYRIGHT_RE.finditer(text):
            for y in m.groups():
                if y and 1995 <= int(y) <= now_year:
                    years.append(int(y))
        if years:
            return max(years)
    return None


def summarise(soup: BeautifulSoup) -> str:
    skip = {"menu", "home", "welcome", "navigation", "search", "close", "cookies", "cookie settings"}
    heading = ""
    for h in soup.find_all(["h1", "h2"]):
        t = " ".join(h.get_text(" ").split())
        if len(t) > 3 and t.lower() not in skip:
            heading = t
            break
    para = ""
    for p in soup.find_all("p"):
        t = " ".join(p.get_text(" ").split())
        if len(t) >= 40 and "cookie" not in t.lower():
            para = t
            break
    out = " - ".join(x for x in (heading, para) if x)
    return out[:297].rstrip() + "..." if len(out) > 300 else out


def page_facts(html: str, final_url: str) -> dict:
    soup = BeautifulSoup(html or "", "html.parser")
    low = (html or "").lower()
    viewport = soup.find("meta", attrs={"name": re.compile("^viewport$", re.I)}) is not None
    contact_form = any(f.find("textarea") or f.find("input", attrs={"type": "email"}) for f in soup.find_all("form"))
    return {
        "https": final_url.lower().startswith("https://"),
        "viewport": viewport,
        "copyright_year": copyright_year(html),
        "builder": detect_builder(html, final_url),
        "contact_form": contact_form,
        "booking": any(n in low for n in BOOKING_NEEDLES),
        "summary": summarise(soup),
    }


def is_template_host(url: str | None) -> bool:
    host = site_domain(url)
    return any(host == h or host.endswith("." + h) for h in TEMPLATE_HOSTS)


# --- agency facts (SPEC 9.3) -------------------------------------------------

WEB_DESIGN_RE = re.compile(r"\b(web\s?design|website\s+design|web\s+development|website\s+development|"
                           r"websites|website\s+build(?:s|ing)?|new\s+website|web\s+build)\b", re.I)
SERVICE_PATTERNS = {
    "SEO": r"\bseo\b|search engine optimi[sz]ation",
    "social media": r"social media|\bsocial\b(?= (?:marketing|management|ads|strategy|content))",
    "PPC": r"\bppc\b|pay[- ]per[- ]click|google ads|paid search|paid social|meta ads|facebook ads|paid media",
    "branding": r"\bbranding\b|brand identity|brand strategy|logo design",
    "content": r"content marketing|copywriting|content creation",
    "email marketing": r"email marketing",
    "video": r"video production|videography",
    "PR": r"public relations|\bpr\b(?: agency| campaigns?| services?)",
}
DEV_ROLE_RE = re.compile(r"\b(?:(?:web|front[- ]?end|back[- ]?end|full[- ]?stack|wordpress|shopify|php|lead|senior|"
                         r"junior|mid[- ]?weight|software)\s+)?(?:developer|engineer)s?\b|\bhead of development\b", re.I)
FREELANCE_DEV_RE = re.compile(r"freelance\s+(?:web\s+)?developer", re.I)
TEAM_COUNT_RE = re.compile(r"\b(?:team of|over|more than)?\s*(\d{1,4})\+?\s*(?:strong team|staff|employees|"
                           r"people|team members|specialists|experts)\b", re.I)
FOUNDER_TITLE_RE = re.compile(r"\b(founder|co-?founder|managing director|\bmd\b|ceo|owner|director)\b", re.I)
SOCIAL_HOSTS = ("facebook.", "instagram.", "linkedin.", "twitter.", "x.com", "tiktok.", "youtube.", "pinterest.",
                "google.", "goo.gl", "apple.com", "clutch.co", "trustpilot.", "behance.", "dribbble.", "vimeo.",
                "wa.me", "whatsapp.", "maps.app")

PAGE_KINDS = {
    "services": re.compile(r"service|what-we-do|what we do|solutions|expertise|capabilities", re.I),
    "team": re.compile(r"team|about|people|who-we-are|who we are|our-story|meet", re.I),
    "careers": re.compile(r"career|jobs|join|vacanc|hiring|work-with-us|work with us", re.I),
    "work": re.compile(r"portfolio|case-stud|case stud|our-work|/work|projects|clients", re.I),
    "contact": re.compile(r"contact", re.I),
}


def visible_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    for s in soup(["script", "style", "noscript", "template"]):
        s.decompose()
    return " ".join(soup.get_text(" ").split())


def team_members(html: str) -> list[dict]:
    """(name, title) pairs from a team page: a short person-like heading followed by a title line."""
    soup = BeautifulSoup(html or "", "html.parser")
    out = []
    for h in soup.find_all(["h2", "h3", "h4", "h5", "strong"]):
        name = " ".join(h.get_text(" ").split())
        if not re.fullmatch(r"[A-Z][a-z'’-]+(?: [A-Z][a-z'’-]+){1,2}", name):
            continue
        title_el = h.find_next(["p", "span", "h4", "h5", "h6", "div"])
        title = " ".join(title_el.get_text(" ").split())[:80] if title_el else ""
        out.append({"name": name, "title": title})
    return out


def agency_facts(pages: dict[str, tuple[str, str]], now_year: int | None = None) -> dict:
    """pages: kind -> (url, html), kinds from PAGE_KINDS plus 'home'."""
    text = {k: visible_text(h) for k, (_, h) in pages.items()}
    all_text = " ".join(text.values())
    sell_text = " ".join(text.get(k, "") for k in ("home", "services"))
    nav = " ".join(BeautifulSoup(h, "html.parser").find("nav").get_text(" ")
                   for _, h in pages.values() if BeautifulSoup(h, "html.parser").find("nav"))
    services = [s for s, pat in SERVICE_PATTERNS.items() if re.search(pat, sell_text + " " + nav, re.I)]
    team_text = text.get("team", "")
    careers_text = text.get("careers", "")
    members = team_members(pages["team"][1]) if "team" in pages else []
    size = None
    m = TEAM_COUNT_RE.search(team_text or all_text)
    if m and 1 <= int(m.group(1)) <= 5000:
        size = int(m.group(1))
    elif len(members) >= 2:
        size = len(members)
    return {
        "sells_web_design": bool(WEB_DESIGN_RE.search(sell_text + " " + nav)),
        "services": services,
        "inhouse_dev": bool(DEV_ROLE_RE.search(team_text)) or any(DEV_ROLE_RE.search(x["title"]) for x in members),
        "hiring_dev": bool(DEV_ROLE_RE.search(careers_text) or FREELANCE_DEV_RE.search(all_text)),
        "team_size": size,
        "team_titles": [x for x in members if FOUNDER_TITLE_RE.search(x["title"])],
    }


def portfolio_links(html: str, base_url: str, limit: int = 3) -> list[str]:
    own = site_domain(base_url)
    soup = BeautifulSoup(html or "", "html.parser")
    out = []
    for a in soup.select("a[href]"):
        url = urljoin(base_url, a["href"])
        host = site_domain(url)
        if not url.startswith("http") or not host or _same_org(host, own) or any(s in host for s in SOCIAL_HOSTS):
            continue
        root = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
        if root not in out:
            out.append(root)
        if len(out) >= limit:
            break
    return out


def linkedin_company(html_pages: list[str]) -> str | None:
    for html in html_pages:
        m = re.search(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/company/[A-Za-z0-9_%\-]+/?", html or "")
        if m:
            return m.group(0)
    return None


def pick_founder(directors: list[dict], titled: list[dict]) -> dict | None:
    """With 3+ directors, prefer the one the team page calls founder/MD/director."""
    rank = lambda t: 0 if re.search(r"founder", t, re.I) else 1 if re.search(r"managing director|\bmd\b|ceo|owner", t, re.I) else 2
    for member in sorted(titled, key=lambda x: rank(x["title"])):
        parts = member["name"].lower().split()
        for d in directors:
            if d["first"].lower() == parts[0] and d["last"].lower().split()[-1] == parts[-1]:
                return d
    return None


# --- HTTP ------------------------------------------------------------------

@dataclass
class Page:
    url: str
    final_url: str
    html: str


class Fetcher:
    """Polite async fetcher: honest UA, robots.txt, 10s timeout, small concurrency."""

    def __init__(self, user_agent: str, concurrency: int = 4):
        import httpx
        self.ua = user_agent
        self.client = httpx.AsyncClient(follow_redirects=True, timeout=TIMEOUT, headers={"User-Agent": user_agent})
        self.sem = asyncio.Semaphore(concurrency)
        self.robots: dict[str, RobotFileParser | None] = {}

    async def _allowed(self, url: str) -> bool:
        p = urlparse(url)
        key = f"{p.scheme}://{p.netloc}"
        if key not in self.robots:
            rp = None
            try:
                r = await self.client.get(key + "/robots.txt")
                if r.status_code == 200:
                    rp = RobotFileParser()
                    rp.parse(r.text.splitlines())
                elif r.status_code in (401, 403):
                    rp = RobotFileParser()
                    rp.disallow_all = True
            except Exception:
                rp = None
            self.robots[key] = rp
        rp = self.robots[key]
        return rp is None or rp.can_fetch(self.ua, url)

    async def get(self, url: str) -> Page | None:
        async with self.sem:
            try:
                if not await self._allowed(url):
                    log.info("robots.txt disallows %s", url)
                    return None
                r = await self.client.get(url)
                ctype = r.headers.get("content-type", "")
                if r.status_code != 200 or ("html" not in ctype and ctype):
                    return None
                return Page(url, str(r.url), r.text[:2_000_000])
            except Exception as e:
                log.debug("fetch failed %s: %s", url, e)
                return None

    async def close(self) -> None:
        await self.client.aclose()


def nav_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """(href, link text) for same-site links, in page order."""
    soup = BeautifulSoup(html or "", "html.parser")
    own = site_domain(base_url)
    out = []
    for a in soup.select("a[href]"):
        url = urljoin(base_url, a["href"].split("#", 1)[0])
        if url.startswith("http") and _same_org(site_domain(url), own) and url.rstrip("/") != base_url.rstrip("/"):
            out.append((url, " ".join(a.get_text(" ").split())))
    return out


def choose_pages(home: Page, audience: str) -> dict[str, str]:
    """kind -> url of extra pages to fetch (beyond the homepage)."""
    links = nav_links(home.html, home.final_url)
    chosen: dict[str, str] = {}
    if audience == "agency":
        for kind in ("services", "team", "careers", "work", "contact"):
            for url, text in links:
                if PAGE_KINDS[kind].search(urlparse(url).path + " " + text) and url not in chosen.values():
                    chosen[kind] = url
                    break
        return dict(list(chosen.items())[:AGENCY_MAX_PAGES - 1])
    for url, text in links:
        if "contact" in (urlparse(url).path + " " + text).lower():
            chosen["contact"] = url
            break
    root = f"{urlparse(home.final_url).scheme}://{urlparse(home.final_url).netloc}"
    for path in SMB_PATHS:
        if len(chosen) >= SMB_MAX_PAGES - 1:
            break
        url = root + path
        if url not in chosen.values() and not (path.startswith("/contact") and "contact" in chosen):
            chosen[path.strip("/")] = url
    return chosen


@dataclass
class EnrichResult:
    status: str                       # ok | no_website | unreachable
    emails: list[str] = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    agency: dict = field(default_factory=dict)
    pages_fetched: int = 0


async def enrich_site(fetcher, website: str | None, audience: str) -> EnrichResult:
    if not website:
        return EnrichResult("no_website")
    home = await fetcher.get(website)
    if not home:
        return EnrichResult("unreachable")
    extra = choose_pages(home, audience)
    pages = await asyncio.gather(*(fetcher.get(u) for u in extra.values()))
    fetched = {"home": home} | {k: p for k, p in zip(extra, pages) if p}
    domain = site_domain(home.final_url)
    emails = rank_emails([e for p in fetched.values() for e in extract_emails(p.html)], domain)
    res = EnrichResult("ok", emails=emails, facts=page_facts(home.html, home.final_url),
                       pages_fetched=len(fetched))
    if audience == "agency":
        kinds = {k: (p.final_url, p.html) for k, p in fetched.items() if k in PAGE_KINDS or k == "home"}
        res.agency = agency_facts(kinds)
        res.agency["linkedin_url"] = linkedin_company([p.html for p in fetched.values()])
        builders = []
        if "work" in fetched:
            sites = portfolio_links(fetched["work"].html, fetched["work"].final_url)
            for p in await asyncio.gather(*(fetcher.get(u) for u in sites)):
                if p:
                    b = detect_builder(p.html, p.final_url)
                    builders.append({"url": p.final_url, "builder": b or "custom/unknown"})
        res.agency["portfolio_builders"] = builders
    return res


# --- pipeline step ---------------------------------------------------------

def _apply(conn, lead: dict, res: EnrichResult, dry_run: bool) -> str:
    """Store facts and move the lead on. Returns a one-line outcome for printing."""
    pid, aud = lead["place_id"], lead["audience"]
    emailable = lead["stage"] == "legal_ok"
    dead_end = "linkedin_only" if aud == "agency" else "call_or_visit"
    f, a = res.facts, res.agency
    founder = None
    if aud == "agency" and a.get("team_titles") and lead.get("directors_json"):
        directors = json.loads(lead["directors_json"])
        if len(directors) >= 3:
            founder = pick_founder(directors, a["team_titles"])
    outcome = res.status
    if dry_run:
        return f"{outcome}, {len(res.emails)} email(s)" + (f", founder {founder['first']}" if founder else "")

    if res.status == "ok":
        conn.execute(
            "INSERT OR REPLACE INTO site_facts (place_id, https, viewport, copyright_year, builder, contact_form,"
            " booking, summary, emails_json, pages_fetched, enrich_status, sells_web_design, services_json,"
            " inhouse_dev, hiring_dev, team_size, portfolio_builders_json, linkedin_url, team_titles_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, f["https"], f["viewport"], f["copyright_year"], f["builder"], f["contact_form"], f["booking"],
             f["summary"], json.dumps(res.emails), res.pages_fetched, "ok",
             a.get("sells_web_design"), json.dumps(a.get("services", [])) if a else None, a.get("inhouse_dev"),
             a.get("hiring_dev"), a.get("team_size"), json.dumps(a.get("portfolio_builders", [])) if a else None,
             a.get("linkedin_url"), json.dumps(a.get("team_titles", [])) if a else None))
    email = res.emails[0] if res.emails else None
    conn.execute("UPDATE leads SET email = ? WHERE place_id = ?", (email, pid))
    if founder:
        conn.execute("UPDATE leads SET founder_first_name=?, founder_last_name=?, match_note=match_note || ?"
                     " WHERE place_id=?", (founder["first"], founder["last"], "; founder from team page", pid))
    conn.commit()

    if res.status == "no_website":
        db.drop(conn, pid, dead_end, "no_website")
        return "no website"
    if res.status != "ok":
        db.drop(conn, pid, dead_end, "no_website")
        return "site unreachable"
    if aud == "agency" and (a.get("team_size") or 0) > 25:
        db.drop(conn, pid, "excluded", "too_big")
        return f"excluded: team of {a['team_size']}"
    if not emailable:
        conn.execute("UPDATE leads SET stage = 'linkedin_only' WHERE place_id = ?", (pid,))
        conn.commit()
        return "facts stored (LinkedIn only)"
    if not email:
        db.drop(conn, pid, dead_end, "no_email")
        return "no email found"
    conn.execute("UPDATE leads SET stage = 'enriched' WHERE place_id = ?", (pid,))
    conn.commit()
    return f"email {email}"


async def run_async(conn, cfg: dict, dry_run: bool = False, fetcher=None, limit: int | None = None):
    own = fetcher is None
    fetcher = fetcher or Fetcher(f"LeadHunter/1.0 (independent web designer; +{cfg.get('portfolio_url', '')})")
    sql = ("SELECT * FROM leads WHERE (stage = 'legal_ok') OR (audience = 'agency' AND stage = 'linkedin_only'"
           " AND drop_reason = 'not_ltd' AND place_id NOT IN (SELECT place_id FROM site_facts)) ORDER BY created_at")
    if limit:
        sql += f" LIMIT {int(limit)}"
    leads = [dict(r) for r in conn.execute(sql)]
    try:
        results = await asyncio.gather(*(enrich_site(fetcher, l["website"], l["audience"]) for l in leads))
    finally:
        if own:
            await fetcher.close()
    return [(lead, _apply(conn, lead, res, dry_run)) for lead, res in zip(leads, results)]


def run(conn, cfg: dict, dry_run: bool = False, fetcher=None, limit: int | None = None):
    return asyncio.run(run_async(conn, cfg, dry_run, fetcher, limit))
