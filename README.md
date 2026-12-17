# LeadHunter

Daily UK lead pipeline for two audiences: small businesses (`smb`, website rebuilds) and small
marketing/SEO/social agencies (`agency`, white-label builds), with a private dashboard.
Full spec: [SPEC.md](SPEC.md).

**Status:** all six milestones are coded and unit-tested against fake APIs (136 tests). None has
passed its acceptance test yet, because those need your API keys, your Gmail and your judgement.
Work through them in order (below).

## Pipeline

| Command | What it does |
|---|---|
| `discover` | Google Places search, both audiences, rotating niche/city combos, hard monthly cap |
| `qualify` | the 06:00 chain: `legal` → `enrich` → `audit` → `score` → `write` → CSV exports |
| `legal` | Companies House: active Ltd/LLP only; agencies get founder names from officers |
| `enrich` | crawls each site (robots.txt, ≤4 pages SMB / ≤6 agency) for emails and facts |
| `audit` | PageSpeed Insights mobile scores; a failure is recorded, never a drop |
| `score` | deterministic score + readable reasons; tiers A/B/C; chains, competitors excluded |
| `write` | Claude Haiku writes email + 2 follow-ups; validator rejects URLs, em dashes, invented figures |
| `send` | approved drafts only: Gmail drafts (`send_mode: draft`) or sends in the window with ramp |
| `replies` | stop logic: reply / opt-out / bounce stop the sequence; out-of-office doesn't |
| `report` | daily plain-text email; `export` writes `exports/pipeline.csv` |
| `linkedin` | `exports/linkedin_today.csv`, 10 founders a day to contact by hand (nothing automated) |
| `dashboard` | the web app on 127.0.0.1:8765 |
| `matches`, `resume`, `hash-password`, `gmail-auth` | spot-checks and setup |

Every command takes `--dry-run`. Run `python -m leadhunter <command> --help` for options.

## Setup on the VM

```bash
git clone <this repo> ~/leadhunter && cd ~/leadhunter
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env          # fill in the keys
.venv/bin/python -m pytest -q                   # 136 tests, no network needed
.venv/bin/python -m leadhunter hash-password    # paste the line it prints into .env
```

**Gmail (once):** in Google Cloud create an OAuth client of type *Desktop app*, download it to
`data/client_secret.json` on your laptop, run `python -m leadhunter gmail-auth` there (it opens a
browser; sign in as `SENDER_EMAIL`), then copy `data/token.json` to `~/leadhunter/data/` on the VM
and `chmod 600` it.

**Dashboard:** it only listens on 127.0.0.1. Don't open any port in the VM firewall or the Oracle
security list. Use Tailscale's HTTPS proxy instead:

```bash
sudo cp deploy/leadhunter-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now leadhunter-dashboard
sudo tailscale serve --bg 8765        # https://<vm-name>.<tailnet>.ts.net, tailnet devices only
```

The login cookie is `Secure`, so use that `https://` address (or `http://127.0.0.1` on the VM itself).

**Cron:** `sudo timedatectl set-timezone Europe/London`, then `crontab deploy/crontab`
(edit the paths first if your user isn't `ubuntu`).

## Acceptance tests (SPEC section 11)

1. **M1:** `discover --niche roofers --city Manchester` and `--niche "marketing agency"`, each
   with `--dry-run` first; then `legal` and `matches -n 10 --audience smb|agency`.
   Pass: 15+ Ltd/LLP leads per audience, 10 hand spot-checks with zero wrong, founder names on agencies.
2. **M2:** `enrich`, `audit`, `score`. The 10 extractor samples are in `tests/test_enrich.py`.
   Check `sells_web_design` / `has_inhouse_dev` on 10 agencies in the dashboard (agree on 8+).
3. **M3:** `write --dry-run --limit 20` prints drafts without storing them. Read 20 per audience.
4. **M4:** dashboard over Tailscale; confirm it doesn't answer on the VM's public IP.
5. **M5:** set `TEST_RECIPIENTS=you+a@gmail.com,you+b@gmail.com` in `.env` and `send_mode: send`.
   Approve a draft, run `send --once`, reply from the test address, run `replies`.
   Try: a normal reply, "no thanks", an out-of-office (auto-reply on), and a bounce.
   **Empty `TEST_RECIPIENTS` and go back to `send_mode: draft` afterwards.**
6. **M6:** leave cron running for a weekday in draft mode; the 18:00 report should arrive.

Then a week of reviewing drafts in the dashboard before follow-ups send at volume.

## How sending works

- `send_mode: draft` (start here): approved first emails become **Gmail drafts**; you press send in
  Gmail. LeadHunter notices you sent it and drafts the follow-ups in the same thread on day 3 and 8.
- `send_mode: send`: approved emails send Mon–Fri 08:30–11:30 London, 2–6 minutes apart, under the
  warm-up ramp (10/20/35/day for weeks 1–3, then `daily_new_leads`; agencies capped at
  `agency_daily_new_leads`). Follow-ups send automatically unless the lead replied, opted out,
  bounced, or you marked them Call booked / Won / Lost.
- Before every send: suppression list (address and domain; freemail domains by address only).
  Bounces over 3% in 7 days pause everything and email you; `python -m leadhunter resume` clears it.
- Greeting and footer (name, business, opt-out line) are added by code, never by the model.

## Notes

- Places calls in a `--dry-run` still count against `places_monthly_cap` (they use real quota).
- Uncontacted leads are deleted after 30 days; their `place_id` is kept so nobody is found twice.
- Companies House matching is conservative: the names must share a word that isn't a trade or
  place word, and two equally good active companies count as ambiguous (`unknown`, never emailed).
- `dashboard/index.html` was built from section 10.1's description because the approved design
  file wasn't supplied. If you have the original, replace it and keep its `api()` calls.
