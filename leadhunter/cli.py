"""Command line: python -m leadhunter <command> [--dry-run]."""
from __future__ import annotations

import argparse
import json
import logging
import sys

from leadhunter import audit, company_check, db, discover, enrich, replies, report, score, write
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
                          audience=args.audience, dry_run=args.dry_run)
    prefix = "[dry run] would store" if args.dry_run else "Stored"
    for lead in result.new:
        print(f"  {lead['audience']:6} {lead['name'][:45]:45}  {_fmt_rating(lead):12}  {(lead['website'] or 'no website')[:45]:45}"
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


def cmd_legal(args, cfg, conn) -> int:
    results = company_check.run(conn, secret("COMPANIES_HOUSE_API_KEY"), dry_run=args.dry_run,
                                limit=args.limit, audience=args.audience)
    for aud in discover.AUDIENCES:
        rows = [(l, m) for l, m in results if l.get("audience", "smb") == aud]
        if not rows:
            continue
        matched = sum(m.legal_status == "ltd_llp" for _, m in rows)
        print(f"{aud}: {len(rows)} checked, {matched} Ltd/LLP, {len(rows) - matched} unknown (never emailed)")
        for lead, m in rows:
            tag = "LTD/LLP" if m.legal_status == "ltd_llp" else "unknown"
            target = f"{m.company_name} ({m.company_number}, {m.company_type})" if m.company_number else ""
            founder = f"  founder: {m.founder_first_name} {m.founder_last_name}" if m.founder_first_name else ""
            print(f"  [{tag:7}] {lead['name'][:40]:40} -> {target}{founder}  {m.note}")
        print()
    totals = conn.execute("SELECT audience, COUNT(*) FROM leads WHERE legal_status = 'ltd_llp' "
                          "GROUP BY audience").fetchall()
    print("Ltd/LLP leads in DB: " + (", ".join(f"{a} {n}" for a, n in totals) or "none"))
    return 0


def cmd_matches(args, cfg, conn) -> int:
    """Print matched Ltd/LLP leads with Companies House links, for hand spot-checks."""
    sql, params = "SELECT * FROM leads WHERE legal_status = 'ltd_llp'", []
    if args.audience:
        sql, params = sql + " AND audience = ?", [args.audience]
    rows = conn.execute(sql + " ORDER BY RANDOM() LIMIT ?", (*params, args.n)).fetchall()
    for r in rows:
        founder = (f"  Founder: {r['founder_first_name']} {r['founder_last_name']} "
                   f"(of {len(json.loads(r['directors_json'] or '[]'))} active director(s))\n"
                   if r["audience"] == "agency" else "")
        print(f"[{r['audience']}] {r['name']}\n{founder}  Places:  {r['address']}  {r['website'] or ''}\n"
              f"  CH:      {r['company_name']} ({r['company_type']}, created {r['date_of_creation']})\n"
              f"  Check:   {company_check.CH_COMPANY_URL.format(r['company_number'])}\n"
              f"  Why:     {r['match_note']}\n")
    total = conn.execute(sql.replace("*", "COUNT(*)", 1), params).fetchone()[0]
    print(f"{len(rows)} shown of {total} matched Ltd/LLP leads")
    return 0


def cmd_enrich(args, cfg, conn) -> int:
    results = enrich.run(conn, cfg, dry_run=args.dry_run, limit=args.limit)
    for lead, outcome in results:
        print(f"  [{lead['audience']:6}] {lead['name'][:40]:40} {outcome}")
    print(f"Enrich: {len(results)} site(s) crawled")
    return 0


def cmd_audit(args, cfg, conn) -> int:
    results = audit.run(conn, secret("PAGESPEED_API_KEY"), dry_run=args.dry_run, limit=args.limit)
    for lead, res in results:
        print(f"  {lead['name'][:40]:40} " + (f"perf {res['perf']} seo {res['seo']} a11y {res['a11y']} lcp {res['lcp']}s"
                                            if res else "audit_failed"))
    print(f"Audit: {len(results)} site(s)")
    return 0


def cmd_score(args, cfg, conn) -> int:
    results = score.run(conn, dry_run=args.dry_run)
    for lead, s, tier, why in results:
        print(f"  [{lead['audience']:6}] {lead['name'][:40]:40} {s:3} {tier}  " + "; ".join(why))
    print(f"Score: {len(results)} lead(s)")
    return 0


def cmd_write(args, cfg, conn) -> int:
    secret("ANTHROPIC_API_KEY")
    results = write.run(conn, cfg, dry_run=args.dry_run, limit=args.limit)
    for lead, draft, problems in results:
        print(f"\n=== [{lead['audience']}] {lead['name']} (tier {lead['tier']}, {lead['score']})")
        if draft:
            for step, subject, body in write.assemble(lead, draft, cfg):
                print(f"--- email {step}: {subject}\n{body}")
        else:
            print("  NO VALID DRAFT: " + "; ".join(problems))
    ok = sum(1 for _, d, _ in results if d)
    print(f"\nWrite: {ok} of {len(results)} drafted" + (" (dry run, not stored)" if args.dry_run else ""))
    return 0


def write_exports(conn, dry_run: bool) -> None:
    if dry_run:
        return
    n1 = company_check.write_call_or_visit(conn, EXPORTS_DIR / "call_or_visit.csv")
    n2 = write.write_manual_concepts(conn, EXPORTS_DIR / "manual_concepts.csv")
    n3 = len(report.write_linkedin(conn, EXPORTS_DIR / "linkedin_today.csv"))
    print(f"exports: call_or_visit.csv {n1} (check TPS/CTPS before calling), manual_concepts.csv {n2},"
          f" linkedin_today.csv {n3}")


def cmd_qualify(args, cfg, conn) -> int:
    """The 06:00 chain after discover: legal filter, crawl, audit, score, write, exports."""
    for step in (cmd_legal, cmd_enrich, cmd_audit, cmd_score, cmd_write):
        print(f"\n##### {step.__name__[4:]}")
        step(args, cfg, conn)
    write_exports(conn, args.dry_run)
    return 0


def _gmail():
    from leadhunter.gmail import Gmail
    return Gmail(DATA_DIR / "token.json")


def _test_recipients() -> list[str]:
    import os
    return [x for x in os.environ.get("TEST_RECIPIENTS", "").split(",") if x.strip()]


def _alert_if_paused(conn, cfg, gmail) -> None:
    import os
    if db.kv_get(conn, "alert_pending") and os.environ.get("REPORT_TO_EMAIL"):
        report.send_alert(gmail, cfg, secret("SENDER_EMAIL"), os.environ["REPORT_TO_EMAIL"],
                          f"Sending is paused: {db.kv_get(conn, 'paused')}\n\nCheck the bounces in Gmail, fix the list,"
                          " then run: python -m leadhunter resume\n")
        db.kv_set(conn, "alert_pending", None)


def cmd_send(args, cfg, conn) -> int:
    from leadhunter.send import Sender
    tests = _test_recipients()
    if tests:
        print(f"TEST MODE: every email goes to {', '.join(tests)} instead of the lead.")
    gmail = None if args.dry_run else _gmail()
    res = Sender(conn, cfg, gmail, secret("SENDER_EMAIL"), tests, dry_run=args.dry_run).run(once=args.once)
    for label, items in (("Gmail drafts created", res.drafted), ("First emails sent", res.sent),
                         ("Follow-ups sent", res.followups), ("Skipped", res.skipped)):
        if items:
            print(f"{label} ({len(items)}):\n  " + "\n  ".join(items))
    print(res.note or f"mode: {cfg.get('send_mode')}; done")
    if gmail:
        _alert_if_paused(conn, cfg, gmail)
    return 0


def cmd_replies(args, cfg, conn) -> int:
    gmail = _gmail()
    found = replies.run(conn, gmail, secret("SENDER_EMAIL"), dry_run=args.dry_run)
    for lead, kind in found:
        print(f"  {kind:9} {lead['name']}")
    print(f"Replies: {len(found)} new")
    if not args.dry_run:
        _alert_if_paused(conn, cfg, gmail)
    return 0


def cmd_report(args, cfg, conn) -> int:
    import os
    sender = secret("SENDER_EMAIL")
    text = report.build(conn, cfg, sender, EXPORTS_DIR)
    if args.dry_run:
        print(text)
        return 0
    gmail = _gmail()
    report.send_report(gmail, cfg, sender, secret("REPORT_TO_EMAIL"), text)
    _alert_if_paused(conn, cfg, gmail)
    print(f"Report sent to {os.environ['REPORT_TO_EMAIL']}")
    return 0


def cmd_export(args, cfg, conn) -> int:
    n = report.export_pipeline(conn, EXPORTS_DIR / "pipeline.csv")
    write_exports(conn, args.dry_run)
    print(f"exports/pipeline.csv: {n} leads")
    return 0


def cmd_linkedin(args, cfg, conn) -> int:
    rows = report.write_linkedin(conn, EXPORTS_DIR / "linkedin_today.csv", dry_run=args.dry_run)
    for r in rows:
        print(f"  {r['founder'] or '(founder unknown)':25} {r['agency'][:35]:35} {r['city']:12} {r['linkedin_search_url']}")
    print(f"linkedin_today.csv: {len(rows)} rows" + (" (dry run)" if args.dry_run else ""))
    return 0


def cmd_resume(args, cfg, conn) -> int:
    print(f"Clearing pause: {db.kv_get(conn, 'paused') or 'not paused'}")
    if not args.dry_run:
        db.kv_set(conn, "paused", None)
        db.kv_set(conn, "alert_pending", None)
    return 0


def cmd_dashboard(args, cfg, conn) -> int:
    import uvicorn
    from leadhunter.server import create_app
    conn.close()
    secret("DASHBOARD_PASSWORD_HASH")
    print(f"Dashboard on http://127.0.0.1:{args.port} (local only; use tailscale serve for your devices)")
    if not args.dry_run:
        uvicorn.run(create_app(cfg=cfg), host="127.0.0.1", port=args.port, proxy_headers=False, log_level="warning")
    return 0


def cmd_bridge(args, cfg, conn) -> int:
    from leadhunter.bridge import serve
    conn.close()
    return serve(cfg)


def cmd_hash_password(args, cfg, conn) -> int:
    import getpass
    from argon2 import PasswordHasher
    pw = getpass.getpass("New dashboard password: ")
    if len(pw) < 12 or pw != getpass.getpass("Again: "):
        raise SystemExit("Passwords must match and be at least 12 characters.")
    print("Add this line to .env:\nDASHBOARD_PASSWORD_HASH='" + PasswordHasher().hash(pw) + "'")
    return 0


def cmd_gmail_auth(args, cfg, conn) -> int:
    from leadhunter.gmail import authorise
    secret_file = DATA_DIR / "client_secret.json"
    if not secret_file.exists():
        raise SystemExit(f"Put your Google OAuth client file at {secret_file} first (see README).")
    if not args.dry_run:
        authorise(secret_file, DATA_DIR / "token.json")
        print("Gmail connected: saved data/token.json. (On a VM setup, copy it to data/ there, chmod 600.)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="leadhunter")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true", help="no API writes, no emails; print what would happen")

    d = sub.add_parser("discover", parents=[common], help="find businesses via Google Places")
    d.add_argument("--niche", help='search term, e.g. roofers or "marketing agency"')
    d.add_argument("--city")
    d.add_argument("--audience", choices=discover.AUDIENCES,
                   help="default: agency if --niche is one of agency_queries, else smb")
    d.set_defaults(func=cmd_discover)

    def stage(name, func, help_, limit=True, audience=False):
        sp = sub.add_parser(name, parents=[common], help=help_)
        if limit:
            sp.add_argument("--limit", type=int, help="only process this many leads")
        if audience:
            sp.add_argument("--audience", choices=discover.AUDIENCES)
        sp.set_defaults(func=func)
        return sp

    stage("qualify", cmd_qualify, "legal filter, enrich, audit, score, write, exports (the daily chain)", audience=True)
    stage("legal", cmd_legal, "Companies House legal filter only", audience=True)
    stage("enrich", cmd_enrich, "crawl websites for emails and facts")
    stage("audit", cmd_audit, "PageSpeed Insights")
    stage("score", cmd_score, "score and tier leads", limit=False)
    stage("write", cmd_write, "write emails with Claude")
    sp = stage("send", cmd_send, "send approved emails and due follow-ups (runs through the window)", limit=False)
    sp.add_argument("--once", action="store_true", help="send at most one email, then stop")
    stage("replies", cmd_replies, "check threads for replies, opt-outs and bounces", limit=False)
    stage("report", cmd_report, "email the daily report", limit=False)
    stage("export", cmd_export, "write exports/pipeline.csv and the other CSVs", limit=False)
    stage("linkedin", cmd_linkedin, "write today's LinkedIn list", limit=False)
    stage("resume", cmd_resume, "clear a bounce-rate pause", limit=False)
    m = stage("matches", cmd_matches, "print matches with Companies House links to spot-check", limit=False, audience=True)
    m.add_argument("-n", type=int, default=10)
    dash = stage("dashboard", cmd_dashboard, "run the dashboard on 127.0.0.1", limit=False)
    dash.add_argument("--port", type=int, default=8765)
    stage("bridge", cmd_bridge, "desktop app only: answer dashboard requests on stdin/stdout (no port)", limit=False)
    stage("hash-password", cmd_hash_password, "make DASHBOARD_PASSWORD_HASH for .env", limit=False)
    stage("gmail-auth", cmd_gmail_auth, "one-time Gmail OAuth (run where you have a browser)", limit=False)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not hasattr(args, "audience"):
        args.audience = None
    if not hasattr(args, "limit"):
        args.limit = None
    _setup_logging(args.verbose)
    load_env()
    cfg = load_config()
    conn = db.connect(DB_PATH)
    try:
        return args.func(args, cfg, conn)
    finally:
        try:
            conn.close()
        except Exception:
            pass
