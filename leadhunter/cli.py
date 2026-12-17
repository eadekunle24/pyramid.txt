"""Command line: python -m leadhunter <command> [--dry-run]."""
from __future__ import annotations

import argparse
import logging
import sys

from leadhunter import company_check, db, discover
from leadhunter.config import DATA_DIR, DB_PATH, EXPORTS_DIR, load_config, load_env, secret

log = logging.getLogger("leadhunter")


def _setup_logging(verbose: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger("leadhunter")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in (logging.StreamHandler(sys.stderr), logging.FileHandler(DATA_DIR / "leadhunter.log")):
        h.setFormatter(fmt)
        root.addHandler(h)


def _fmt_rating(lead: dict) -> str:
    if lead.get("rating") is None:
        return "no rating"
    return f"{lead['rating']:.1f} ({lead.get('review_count') or 0})"


def cmd_discover(args, cfg, conn) -> int:
    result = discover.run(conn, cfg, secret("PLACES_API_KEY"), niche=args.niche, city=args.city,
                          dry_run=args.dry_run)
    prefix = "[dry run] would store" if args.dry_run else "Stored"
    for lead in result.new:
        print(f"  {lead['name'][:45]:45}  {_fmt_rating(lead):12}  {(lead['website'] or 'no website')[:45]:45}"
              f"  {lead['address'] or ''}")
    print(f"\n{prefix} {len(result.new)} new leads from {len(result.combos)} combo(s): "
          f"{', '.join(result.combos) or '-'}")
    print(f"Skipped: {result.skipped_seen} already seen, {result.skipped_not_operational} not operational")
    print(f"Places calls this run: {result.calls}; this month: "
          f"{db.api_count(conn, discover.API_NAME)}/{cfg['places_monthly_cap']}"
          + ("  (CAP REACHED)" if result.cap_hit else ""))
    if args.dry_run:
        print("Note: Places calls made in a dry run still count against the monthly cap.")
    return 0


def cmd_qualify(args, cfg, conn) -> int:
    results = company_check.run(conn, secret("COMPANIES_HOUSE_API_KEY"), dry_run=args.dry_run,
                                limit=args.limit)
    matched = [(l, m) for l, m in results if m.legal_status == "ltd_llp"]
    print(f"Companies House: {len(results)} checked, {len(matched)} Ltd/LLP, "
          f"{len(results) - len(matched)} unknown (never emailed)\n")
    for lead, m in results:
        tag = "LTD/LLP" if m.legal_status == "ltd_llp" else "unknown"
        target = f"{m.company_name} ({m.company_number}, {m.company_type})" if m.company_number else ""
        print(f"  [{tag:7}] {lead['name'][:40]:40} -> {target}  {m.note}")
    if not args.dry_run:
        n = company_check.write_call_or_visit(conn, EXPORTS_DIR / "call_or_visit.csv")
        print(f"\nexports/call_or_visit.csv: {n} rows (check TPS/CTPS before cold calling)")
    return 0


def cmd_matches(args, cfg, conn) -> int:
    """Print matched Ltd/LLP leads with Companies House links, for hand spot-checks."""
    rows = conn.execute("SELECT * FROM leads WHERE legal_status = 'ltd_llp' ORDER BY RANDOM() LIMIT ?",
                        (args.n,)).fetchall()
    for r in rows:
        print(f"{r['name']}\n  Places:  {r['address']}  {r['website'] or ''}\n"
              f"  CH:      {r['company_name']} ({r['company_type']}, created {r['date_of_creation']})\n"
              f"  Check:   {company_check.CH_COMPANY_URL.format(r['company_number'])}\n"
              f"  Why:     {r['match_note']}\n")
    total = conn.execute("SELECT COUNT(*) FROM leads WHERE legal_status = 'ltd_llp'").fetchone()[0]
    print(f"{len(rows)} shown of {total} matched Ltd/LLP leads")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="leadhunter")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("discover", help="find businesses via Google Places")
    d.add_argument("--niche")
    d.add_argument("--city")
    d.add_argument("--dry-run", action="store_true", help="print results, store nothing")
    d.set_defaults(func=cmd_discover)

    q = sub.add_parser("qualify", help="legal filter via Companies House (M1)")
    q.add_argument("--dry-run", action="store_true", help="print matches, store nothing")
    q.add_argument("--limit", type=int, help="only check this many pending leads")
    q.set_defaults(func=cmd_qualify)

    m = sub.add_parser("matches", help="print matched leads with Companies House links to spot-check")
    m.add_argument("-n", type=int, default=10)
    m.add_argument("--dry-run", action="store_true", help="(read-only anyway)")
    m.set_defaults(func=cmd_matches)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    load_env()
    cfg = load_config()
    conn = db.connect(DB_PATH)
    try:
        return args.func(args, cfg, conn)
    finally:
        conn.close()
