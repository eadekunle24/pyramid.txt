# LeadHunter

Daily UK lead pipeline for two audiences: small businesses (`smb`, website rebuilds) and
marketing/SEO/social agencies (`agency`, white-label builds). Full spec: [SPEC.md](SPEC.md).
Status: **milestone 1 of section 11** (discover + legal filter, both audiences).

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env && chmod 600 .env   # then fill in PLACES_API_KEY and COMPANIES_HOUSE_API_KEY
python -m pytest -q
```

## M1 acceptance test (SPEC section 11)

```bash
python -m leadhunter discover --niche roofers --city Manchester --dry-run
python -m leadhunter discover --niche "marketing agency" --city Manchester --dry-run
python -m leadhunter discover --niche roofers --city Manchester            # stores (up to 3 Places calls)
python -m leadhunter discover --niche "marketing agency" --city Manchester # audience inferred from agency_queries
python -m leadhunter qualify                       # Companies House filter; agencies also get founder names
python -m leadhunter matches -n 10                 # random matches + CH links (add --audience agency|smb)
```

Pass: at least 15 Ltd/LLP leads **per audience**, 10 hand spot-checks with zero wrong matches,
and agency leads show a founder first name from the officers endpoint.
If one search gives fewer than 15, run another (e.g. `--niche plumbers` or `--niche "SEO agency"`).

Leads with no confident match are never emailed: SMB ones go to `exports/call_or_visit.csv`
(check TPS/CTPS before calling), agency ones get stage `linkedin_only` (the LinkedIn list is M6).

## Notes

- Places calls made during `--dry-run` still count against `places_monthly_cap`, because they still use quota.
- `discover` with no arguments rotates through niche/city combos (least recently run first) and spreads the remaining monthly allowance over the weekdays left.
- The 30-day retention sweep deletes uncontacted leads but keeps their `place_id` in `seen_places`, so nobody is rediscovered and contacted later.
- Matching is deliberately conservative: a name match must share a word that isn't a trade or place word, and two equally good active companies count as ambiguous (`unknown`).
- Agency founder = earliest-appointed active individual director. With 3+ directors the note says
  to confirm from the team page; that website check is part of M2 (enrich).
- `dashboard/index.html` (the approved design) is needed from M4 on. Add it to `dashboard/`.
