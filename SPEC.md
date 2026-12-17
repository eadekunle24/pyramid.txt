# LeadHunter: build spec

Paste this file into the root of a new repo and tell Claude Code: "Read SPEC.md and build milestone 1. Stop when its acceptance test passes."

Build one milestone at a time. Do not start the next until the current one passes.

---

## 1. What this is

A daily pipeline that finds UK businesses with a weak web presence, keeps only the ones I can legally cold email, writes a short personal email for each, sends it from my own mailbox, follows up twice, and stops the moment they reply.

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

## 7. Milestones and acceptance tests

1. **M1 discover + legal filter.** `python -m leadhunter discover --niche roofers --city Manchester --dry-run` prints results; a real run stores them; `qualify` marks each as Ltd/LLP or unknown. Pass: at least 15 matched Ltd/LLP leads, and I spot-check 10 matches by hand against Companies House with zero wrong matches.
2. **M2 enrich + audit + score.** Pass: email found for a sensible share of Ltd leads, junk emails filtered (unit tests for the extractor with 10 tricky HTML samples), every lead has a score and readable reasons.
3. **M3 writer.** Pass: 20 generated emails, none contain a URL, em dash, or invented fact (validator unit tests); I read them and would send them.
4. **M4 send + follow-ups + replies.** Test only with my own two test addresses. Pass: drafts appear in Gmail; in send mode, follow-up lands in the same thread; replying from the test address stops the sequence; replying "no thanks" suppresses it; an out-of-office does not stop it; a fake bounce is detected.
5. **M5 cron + report.** Pass: a full day runs unattended in draft mode and the report arrives.

Only after M5, and a week of reviewing drafts, switch `send_mode: send`.

## 8. One-time setup (me, not Claude Code)

- Buy a separate outreach domain (not my main one), set up one Google Workspace mailbox on it
- Set SPF, DKIM, DMARC (`p=none` to start) on that domain
- Google Cloud project: enable Places API (New), PageSpeed Insights API, Gmail API; set a **budget alert at £1** and per-API quota caps
- Companies House developer account + API key
- Anthropic API key with a low monthly spend limit
- Let the mailbox warm up: send/receive normal emails for 2 weeks before outreach

## 9. Out of scope (do not build)

CRM interface, quote generator, contract generator, ad detection, open tracking pixels, non-UK markets (each country has different cold email rules; check before adding), any SaaS or multi-user features.
