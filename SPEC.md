# LeadHunter: build spec

Put this file and `dashboard/index.html` (the approved dashboard design) into a new repo, then tell Claude Code: "Read SPEC.md and build milestone 1 from section 11. Stop when its acceptance test passes."

Build one milestone at a time. Do not start the next until the current one passes.

---

## 1. What this is

One build, two audiences, one dashboard:

- **Small businesses** (`smb`): UK businesses with a weak web presence. Pitch: a website rebuild.
- **Agencies** (`agency`): small marketing/SEO/social agencies that sell websites but don't build them. Pitch: white-label builds (section 9).

The pipeline finds both, keeps only the ones I can legally cold email, writes a short personal email for each, sends it from my own mailbox, follows up twice, and stops the moment they reply. I review and control everything from a web dashboard (section 10). Both audiences are built together, at every milestone.

I sell website rebuilds (and later, simple automations) as a freelancer. Portfolio: emanwebdev.netlify.app

**Design rule:** data collection is plain, deterministic Python. Claude is only used at the end to write emails. No AI web searching for leads.

## 2. Stack

- Python 3.11+, single repo, no web framework
- SQLite (`data/leadhunter.db`)
- `requests`, `httpx` (async crawling), `beautifulsoup4`, `rapidfuzz`, `python-dotenv`, `google-api-python-client`, `google-auth-oauthlib`, `anthropic`
- Runs on my Oracle Cloud Always Free VM via cron
- Secrets and personal addresses live in `.env` (chmod 600, in `.gitignore`), never in code or config. Never log secrets.

## 3. Config

`.env` (I fill these in myself):

```
PLACES_API_KEY=
PAGESPEED_API_KEY=
COMPANIES_HOUSE_API_KEY=
ANTHROPIC_API_KEY=
SENDER_EMAIL=          # outreach mailbox on the outreach domain
REPORT_TO_EMAIL=       # where the daily report goes
```

`config.yaml`:

```yaml
market: UK
audiences: [smb, agency]     # both run every day
niches: [roofers, plumbers, electricians, joiners, landscapers, beauty salons, barbers, restaurants, dentists]
cities: [Manchester, Salford, Bolton, Wigan, Stockport, Oldham, Preston, Liverpool, Leeds]
daily_new_leads: 50          # first emails per day once warmed up
send_mode: draft             # draft | send
send_window: "08:30-11:30"   # Europe/London
followup_days: [3, 8]        # business days after first email
places_monthly_cap: 900      # hard stop under the free tier
min_tier_to_email: B
sender_name: "Emmanuel Adekunle"
sender_business: "Eman Web Dev"
portfolio_url: "https://emanwebdev.netlify.app"
```

## 4. Pipeline stages

### 4.1 discover.py (Google Places API, Text Search New)

- POST `https://places.googleapis.com/v1/places:searchText`, `textQuery = "{niche} in {city}"`, `regionCode = "GB"`, `pageSize = 20`, follow `nextPageToken` up to 3 pages.
- Field mask: `places.id,places.displayName,places.formattedAddress,places.websiteUri,places.nationalPhoneNumber,places.rating,places.userRatingCount,places.businessStatus`
- Skip anything where `businessStatus != OPERATIONAL`.
- Skip any `place_id` already in the DB (ever), so nobody is contacted twice.
- Every request increments `api_usage`. If the month's count would pass `places_monthly_cap`, stop and log it. Never exceed it.
- Rotate niche/city combos so each day hits fresh areas (store last run per combo).
- Data retention: keep only what the outreach log needs. Delete leads that were never contacted after 30 days.

### 4.2 company_check.py (Companies House, the legal filter)

UK PECR: unsolicited marketing email to **limited companies / LLPs** is allowed with clear sender identity and an opt-out. **Sole traders and ordinary partnerships need consent**, so they must never be emailed.

- Companies House API (free key), `GET /search/companies?q={name}`, basic auth with key as username. Respect the rate limit (back off on 429).
- Match rules: fuzzy name score >= 85 (`rapidfuzz.token_set_ratio`, strip "ltd", "limited", "&", punctuation) **and** postcode district matches the Places address (or registered office in the same town).
- Accept only `company_status == active` and `company_type` in `ltd, llp, plc, private-limited-guarant-nsc, private-limited-guarant-nsc-limited-exemption`.
- Store `company_number`, `company_type`, `date_of_creation`.
- No confident match = `legal_status = unknown` and **excluded from email**. Put these on a separate `call_or_visit.csv` (check CTPS/TPS before cold calling).

### 4.3 enrich.py (website crawl)

For each Ltd/LLP lead with a website:

- Fetch homepage + up to 3 of `/contact`, `/contact-us`, `/about`, `/about-us` (and any nav link containing "contact"). Max 4 pages, 10s timeout, honest User-Agent, respect robots.txt.
- Extract emails from `mailto:` links and visible text (regex). Decode simple obfuscation (`[at]`, `(at)`).
- Drop junk: image filenames, `sentry`, `wixpress`, `example.com`, `noreply`, `godaddy`, placeholder addresses.
- Prefer an address on the business's own domain. Rank: named person > `info@` / `hello@` / `enquiries@` > others.
- Also record:
  - `has_https`, `has_viewport_meta`
  - `copyright_year` (from footer text)
  - `site_builder` (meta generator / known markers: Wix, Squarespace, GoDaddy, WordPress, Weebly)
  - `has_contact_form`, `has_online_booking`
  - one-line text summary of the homepage (first meaningful H1/H2 + intro paragraph, max 300 chars) for the email writer
- No email found = drop from email list (add to `call_or_visit.csv`).

### 4.4 audit.py (PageSpeed Insights)

- `GET https://www.googleapis.com/pagespeedonline/v5/runPagespeed?url=...&strategy=mobile&category=performance&category=seo&category=accessibility&key=...`
- Store the 3 category scores and LCP seconds. Throttle to stay well inside the free quota. Retry once on failure, then mark `audit_failed` (not a reason to drop).

### 4.5 score.py (deterministic, transparent)

Score 0 to 100. Store the reasons list next to the score so I can see why.

| Signal | Points |
|---|---|
| Rating >= 4.3 and >= 30 reviews (good, busy business) | +25 |
| Rating >= 4.0 and >= 10 reviews | +10 |
| Mobile performance < 50 | +15 |
| SEO score < 80 | +10 |
| No viewport meta (not mobile friendly) | +15 |
| Copyright year 3+ years old | +10 |
| No HTTPS | +10 |
| Free/template builder subdomain or obvious template | +10 |
| Company created in last 12 months | +15 |
| Email on own domain | +5 |
| Rating < 3.5 | -20 |
| Looks like a chain/franchise (same name in 3+ results, or national brand) | exclude |

Tiers: **A >= 60**, **B 40 to 59**, **C < 40** (not emailed). Cap at 100.

### 4.6 write.py (Claude writes the emails)

- Anthropic API, Haiku model (cost is pennies a day at this volume). Key from `.env`.
- Input: only the facts collected above (name, niche, city, rating, review count, audit scores, copyright year, builder, homepage summary). **The model must never state anything not in the input.** If a fact isn't present, it doesn't get mentioned.
- Rules for the first email:
  - Plain text, 60 to 90 words, no links, no images
  - Opens with one specific, true observation about their site (from the facts), framed as lost customers, not an insult
  - Mentions their reviews if strong ("your reviews are clearly earning you the work")
  - Offers to make a free **concept** of a new homepage. Never say "mockup".
  - One simple ask: "Want me to put one together?"
  - Natural, confident, British spelling, no hype words, **no em dashes**, no "I hope this finds you well"
  - Subject: short, lowercase, specific (e.g. "quick one about {business} site")
  - Footer: sender name, business name, and "If you'd rather not hear from me, just reply 'no thanks' and I won't email again."
- Follow-up 1 (day 3): 2 sentences, bumps the offer, same thread.
- Follow-up 2 (day 8): 2 sentences, polite close ("I'll leave it here").
- Validate output: reject and regenerate if it contains a URL, an em dash, a figure not in the input, or is over 110 words.
- **Tier A leads** also go on `manual_concepts.csv` so I can build a real concept + Loom for them by hand.

### 4.7 send.py (Gmail API, own domain)

- OAuth to the `SENDER_EMAIL` mailbox (Google Workspace on the outreach domain). Scopes: `gmail.send`, `gmail.readonly`, `gmail.compose`.
- `send_mode: draft` creates Gmail drafts only. `send_mode: send` sends.
- **Warm-up ramp** (enforced in code, based on the mailbox's first send date): week 1 = 10/day, week 2 = 20, week 3 = 35, week 4+ = `daily_new_leads`.
- Send only inside `send_window`, Mon to Fri, with random 2 to 6 minute gaps.
- Header: `List-Unsubscribe: <mailto:{SENDER_EMAIL}?subject=unsubscribe>`.
- Store `gmail_message_id`, `thread_id`, `rfc822_message_id`, `sent_at` per message.
- Follow-ups are sent **in the same thread** (`threadId`, `In-Reply-To`, `References`), using the original subject with "Re: ".

### 4.8 replies.py (stop logic, runs every 30 min, 08:00 to 18:00)

Before any follow-up is sent, and on every run:

- Fetch each active thread. If any message is from someone other than me:
  - From `mailer-daemon` / `postmaster` / delivery failure = `bounced`, stop sequence, suppress address.
  - Has `Auto-Submitted: auto-replied` header or an out-of-office subject = ignore (sequence continues).
  - Contains "unsubscribe", "no thanks", "remove", "stop", "not interested" = `opted_out`, stop, add to `suppression` forever.
  - Anything else = `replied`, stop sequence, flag in report as HOT.
- Suppression list is checked before every send, ever, by email **and** domain.
- If bounces in the last 7 days exceed 3% of sends, pause all sending and alert me.

### 4.9 report.py (daily email to me at 18:00)

Plain text email to `REPORT_TO_EMAIL`:

- **Replies** at the top (business, snippet, Gmail link)
- New leads found, and how many dropped at each stage (no website, not Ltd/LLP, no email, tier C, chain)
- Drafted/sent today, follow-ups sent
- Bounces, opt-outs, bounce rate
- Places API calls used this month / cap
- Counts of `call_or_visit.csv` and `manual_concepts.csv`

Also `python -m leadhunter export` writes `exports/pipeline.csv` (my CRM for now).

## 5. Data model (SQLite)

- `leads` (place_id PK, name, niche, city, address, phone, website, rating, review_count, legal_status, company_number, company_type, date_of_creation, email, score, tier, reasons_json, stage, created_at)
- `site_facts` (place_id FK, https, viewport, copyright_year, builder, contact_form, booking, summary, perf, seo, a11y, lcp)
- `messages` (id, place_id FK, step [1,2,3], subject, body, status [draft/sent/failed], gmail_message_id, thread_id, rfc822_id, sent_at)
- `outcomes` (place_id FK, status [active/replied/opted_out/bounced/finished], updated_at)
- `suppression` (email, domain, reason, added_at)
- `api_usage` (api, month, count)
- `runs` (combo, last_run_at)

## 6. Cron (Europe/London)

```
0 6 * * 1-5        python -m leadhunter discover && python -m leadhunter qualify   # company_check, enrich, audit, score, write
30 8 * * 1-5       python -m leadhunter send       # runs through the send window
*/30 8-18 * * 1-5  python -m leadhunter replies
0 18 * * 1-5       python -m leadhunter report
```

Every command supports `--dry-run` (no API writes, no emails, prints what it would do).

## 7. Milestones

See section 11 (one build covering both audiences and the dashboard).

## 8. One-time setup (me, not Claude Code)

- Buy a separate outreach domain (not my main one), set up one Google Workspace mailbox on it
- Set SPF, DKIM, DMARC (`p=none` to start) on that domain
- Install Tailscale on the VM and my phone/laptop (for the dashboard)
- Google Cloud project: enable Places API (New), PageSpeed Insights API, Gmail API; set a **budget alert at £1** and per-API quota caps
- Companies House developer account + API key
- Anthropic API key with a low monthly spend limit
- Let the mailbox warm up: send/receive normal emails for 2 weeks before outreach

## 9. Agency audience (white-label prospecting)

The second audience, built at the same time as the first. Every stage in section 4 branches on `lead.audience`; agency-specific behaviour is below. Every table row carries an `audience` column.

### 9.1 Config

```yaml
agency_queries: [marketing agency, SEO agency, social media agency, digital marketing agency, PPC agency, branding agency]
agency_cities: [Manchester, Salford, Leeds, Liverpool, Preston, Bolton, Stockport]
agency_daily_new_leads: 10
```

### 9.2 Discover and legal filter

- Same Places search, using `agency_queries` x `agency_cities`.
- Same Companies House filter (Ltd/LLP only). Unmatched = LinkedIn list only, never emailed.
- **Founder name:** call Companies House `GET /company/{company_number}/officers`, take active directors. Use the first name in the greeting (`Hi Sarah,`). If there are 3+ active directors, also check the website team page and prefer anyone titled founder, MD or director.
- Skip companies with more than ~25 staff (team page count, or "about" text), since they'll have in-house developers.

### 9.3 Enrich (agency-specific facts)

Crawl homepage, services, team/about, careers/jobs pages (max 6 pages). Record:

- `sells_web_design`: services/nav text mentions "web design", "website", "web development"
- `services_list`: the other services they sell (SEO, social, PPC, branding), used to fill `[SEO / social / ads]` in the email
- `has_inhouse_dev`: team page lists a developer / web developer / front-end / full-stack role
- `hiring_web_dev`: careers page mentions a web developer or freelance developer
- `team_size_estimate`
- `portfolio_builders`: if they have a portfolio/work page, detect the builder on up to 3 linked client sites (Wix, Squarespace, WordPress theme, GoDaddy)
- `linkedin_company_url`: if linked on their own site

### 9.4 Score (agencies)

| Signal | Points |
|---|---|
| Sells web design and no in-house dev | +40 |
| Hiring a web developer (or did recently) | +25 |
| Team of 1 to 10 | +15 |
| Portfolio sites on Wix/Squarespace/template | +10 |
| Sells SEO or paid ads (their results depend on site quality) | +10 |
| Has in-house dev | exclude |
| Doesn't sell web design at all | -20 (still eligible, lower priority) |
| Pure web design/dev agency (competitor) | exclude |

Tiers as before: A >= 60, B 40 to 59, C < 40 not emailed.

### 9.5 Writer (agencies)

- Same validator rules (no URL in first email, no em dash, nothing not in the input, under 110 words).
- Pitch: white-label builds, their branding, they keep the client, fixed prices, about a week for a 5-page site, mobile speed, editable handover, discounted first homepage as a trial.
- Personalise with one real fact: the services they sell, or that they're hiring a developer.
- Ask: "Want me to send over a few recent concepts?"
- Follow-ups day 3 and day 8, same as before.

### 9.6 LinkedIn list (manual, never automated)

Do **not** automate anything on LinkedIn (no scraping, no auto-connect, no auto-messages). It breaks LinkedIn's terms and gets accounts restricted.

Instead, every day write `exports/linkedin_today.csv` with up to 10 rows: founder name, agency, city, score, the reason it scored, and a LinkedIn people-search URL (`https://www.linkedin.com/search/results/people/?keywords={first}%20{last}%20{agency}`). Include sole-trader freelancers and unmatched agencies here, since they can't be emailed. I send connection requests by hand.

## 10. Dashboard

A small private web app on the VM so I can see and control everything from my phone or laptop.

### 10.1 Reference design

`dashboard/index.html` in this repo is the approved design, built with sample data. **Keep its look exactly** (Schibsted Grotesk, white with emerald `#00a86b` and pale pink `#ffd6e0` blocks, dark mode). Replace the hard-coded `D` object with data fetched from the API below. Do not redesign it.

Views (hash routed): `#today-view` (replies waiting, weekly funnel, KPIs, drafts to approve), `#leads` (searchable/filterable table, lead detail panel with score reasons and status), `#linkedin` (today's list with copy-note and LinkedIn search buttons).

### 10.2 Server

- FastAPI + Uvicorn, serves `dashboard/index.html` and a JSON API from the same SQLite DB.
- `GET /api/summary` (week sent, replies, bounce rate, opt-outs, Places usage/cap, funnel counts)
- `GET /api/replies` (unhandled replies: lead, snippet, received_at, Gmail thread link)
- `GET /api/drafts` (pending first emails: lead, audience, tier, subject, body)
- `POST /api/drafts/{id}/approve` and `POST /api/drafts/{id}/skip` (undo = `POST /api/drafts/{id}/reset` within 5 minutes)
- `GET /api/leads?q=&audience=&tier=&status=` and `GET /api/leads/{id}`
- `POST /api/leads/{id}/status` with one of: Draft, Emailed, Follow-up 1 sent, Follow-up 2 sent, Replied, Call booked, Won, Lost, Opted out. Won/Lost/Call booked also stop any active sequence.
- `GET /api/linkedin` (today's list)
- **Approval flow:** in `send_mode: draft`, nothing sends until approved here. `send.py` only sends approved drafts. Follow-ups for approved leads send automatically unless stopped.

### 10.3 Access and security

- Bind to `127.0.0.1` only. **Do not open a port on the VM's firewall or Oracle security list.**
- Access via Tailscale (free): install on the VM and my phone/laptop, reach it at the VM's Tailscale address.
- Also require a login: single user, password hash (argon2) in `.env` as `DASHBOARD_PASSWORD_HASH`, session cookie (HttpOnly, Secure, SameSite=Strict), rate-limit login attempts.
- All values from the DB are rendered as text (the reference page already escapes everything; keep that).
- Runs as a systemd service that restarts on failure.

## 11. Milestones and acceptance tests (one build, both audiences)

This replaces section 7. Each milestone covers **both** audiences.

1. **M1 discover + legal filter.** Dry-run then real run for `roofers in Manchester` and `marketing agency in Manchester`. Pass: at least 15 Ltd/LLP leads per audience; I spot-check 10 Companies House matches with zero wrong; agency leads have founder first names from the officers endpoint.
2. **M2 enrich + audit + score.** Pass: email extractor unit tests (10 tricky HTML samples) pass; every lead has a score with readable reasons; on 10 agencies I agree with `sells_web_design` / `has_inhouse_dev` on at least 8.
3. **M3 writer.** Pass: 20 emails per audience, none contain a URL, em dash or invented fact (validator unit tests); I'd send them.
4. **M4 dashboard.** Pass: dashboard matches the reference design, shows real data from M1 to M3, approve/skip/undo and status changes persist, login works, reachable over Tailscale and not from the public internet.
5. **M5 send + follow-ups + replies.** Test with my own two test addresses only. Pass: approved drafts send in the window; follow-up lands in the same thread; a reply stops the sequence and appears in the dashboard; "no thanks" suppresses; out-of-office doesn't stop it; a fake bounce is detected.
6. **M6 cron + report + LinkedIn list.** Pass: a full day runs unattended, the daily email report arrives, and the LinkedIn view fills.

Run a week reviewing drafts in the dashboard before turning on automatic sending of follow-ups at volume.

## 12. Out of scope (do not build)

CRM interface, quote generator, contract generator, ad detection, open tracking pixels, non-UK markets (each country has different cold email rules; check before adding), any SaaS or multi-user features.
