# LeadHunter

Daily UK lead pipeline. Full spec: [SPEC.md](SPEC.md). Status: **milestone 1** (discover + legal filter).

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env && chmod 600 .env   # then fill in PLACES_API_KEY and COMPANIES_HOUSE_API_KEY
python -m pytest -q
```

## M1 acceptance test

```bash
python -m leadhunter discover --niche roofers --city Manchester --dry-run   # prints, stores nothing
python -m leadhunter discover --niche roofers --city Manchester             # stores (up to 3 Places calls)
python -m leadhunter qualify                                                # Companies House legal filter
python -m leadhunter matches -n 10                                          # 10 random matches + CH links to check by hand
```

Pass: at least 15 Ltd/LLP matches, and 10 hand spot-checks with zero wrong matches.
If one combo gives fewer than 15, run another (e.g. `--niche plumbers --city Manchester`).

Unmatched leads go to `exports/call_or_visit.csv` and are never emailed. Check TPS/CTPS before calling any of them.

## Notes

- Places calls made during `--dry-run` still count against `places_monthly_cap`, because they still use quota.
- `discover` with no arguments rotates through niche/city combos (least recently run first) and spreads the remaining monthly allowance over the weekdays left.
- The 30-day retention sweep deletes uncontacted leads but keeps their `place_id` in `seen_places`, so nobody is rediscovered and contacted later.
- Matching is deliberately conservative: a name match must share a word that isn't a trade or place word, and two equally good active companies count as ambiguous (`unknown`).
