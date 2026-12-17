"""Section 10: private dashboard. FastAPI on 127.0.0.1 only; reach it over Tailscale (tailscale serve).

Run:  python -m leadhunter dashboard        (binds 127.0.0.1:8765)
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, RedirectResponse

from leadhunter import db, report, replies
from leadhunter.config import DB_PATH, ROOT

DASHBOARD_DIR = ROOT / "dashboard"
COOKIE = "lh_session"
SESSION_TTL = 7 * 24 * 3600
LOGIN_WINDOW, LOGIN_MAX_FAILS = 15 * 60, 5
UNDO_SECONDS = 5 * 60
STATUSES = ["Draft", "Emailed", "Follow-up 1 sent", "Follow-up 2 sent", "Replied", "Call booked", "Won", "Lost",
            "Opted out"]
STOPS_SEQUENCE = {"Call booked": "finished", "Won": "finished", "Lost": "finished", "Opted out": "opted_out",
                  "Replied": "replied"}


def create_app(db_path: Path | str = DB_PATH, password_hash: str | None = None, cfg: dict | None = None,
               sender: str | None = None, trusted: bool = False) -> FastAPI:
    """trusted=True is only for the desktop app's bridge, which talks over a pipe and opens no port."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    pw_hash = password_hash if password_hash is not None else os.environ.get("DASHBOARD_PASSWORD_HASH", "")
    hasher = PasswordHasher()
    sessions: dict[str, float] = {}
    fails: list[float] = []
    cfg = cfg or {}
    sender = sender if sender is not None else os.environ.get("SENDER_EMAIL", "")

    def conn() -> sqlite3.Connection:
        # One connection per request; FastAPI may open it on one thread and use it on another.
        c = db.connect(db_path, check_same_thread=False)
        try:
            yield c
        finally:
            c.close()

    def authed(request: Request) -> bool:
        if trusted:
            return True
        tok = request.cookies.get(COOKIE)
        exp = sessions.get(tok or "")
        if not exp or exp < time.time():
            sessions.pop(tok or "", None)
            return False
        return True

    def require(request: Request) -> None:
        if not authed(request):
            raise HTTPException(401, "login required")

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # --- auth ---------------------------------------------------------------
    @app.get("/login")
    def login_page():
        return FileResponse(DASHBOARD_DIR / "login.html")

    @app.post("/login")
    async def login(request: Request):
        now = time.time()
        fails[:] = [t for t in fails if now - t < LOGIN_WINDOW]
        if len(fails) >= LOGIN_MAX_FAILS:
            return JSONResponse({"error": "Too many attempts. Try again in 15 minutes."}, 429)
        try:
            password = str((await request.json()).get("password", ""))
        except (ValueError, AttributeError):
            password = ""
        ok = False
        if pw_hash and password:
            try:
                ok = hasher.verify(pw_hash, password)
            except (VerificationError, InvalidHashError):
                ok = False
        if not ok:
            fails.append(now)
            return JSONResponse({"error": "Wrong password."} if pw_hash else
                                {"error": "DASHBOARD_PASSWORD_HASH is not set in .env."}, 401)
        tok = secrets.token_urlsafe(32)
        sessions[tok] = now + SESSION_TTL
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, tok, max_age=SESSION_TTL, httponly=True, secure=True, samesite="strict", path="/")
        return resp

    @app.post("/logout")
    def logout(request: Request):
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/")
    def index(request: Request):
        if not authed(request):
            return RedirectResponse("/login", 303)
        # data-server tells the page it is served by this API (not the desktop app or the preview).
        page = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(page.replace('<html lang="en-GB">', '<html lang="en-GB" data-server>', 1))

    # --- API ----------------------------------------------------------------
    @app.get("/api/summary", dependencies=[Depends(require)])
    def summary(c=Depends(conn)):
        week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
        q = lambda sql, *a: c.execute(sql, a).fetchone()[0]
        bounced, sent, rate = replies.bounce_rate(c)
        funnel = {}
        for aud in ("smb", "agency"):
            w = "audience=? AND created_at>=?"
            funnel[aud] = [
                {"label": "Found", "n": q(f"SELECT COUNT(*) FROM leads WHERE {w}", aud, week)},
                {"label": "Ltd/LLP", "n": q(f"SELECT COUNT(*) FROM leads WHERE {w} AND legal_status='ltd_llp'", aud, week)},
                {"label": "Email found", "n": q(f"SELECT COUNT(*) FROM leads WHERE {w} AND email IS NOT NULL", aud, week)},
                {"label": "Tier A or B", "n": q(f"SELECT COUNT(*) FROM leads WHERE {w} AND tier IN ('A','B')", aud, week)},
                {"label": "Drafted", "n": q(f"SELECT COUNT(*) FROM leads WHERE {w} AND stage='written'", aud, week)},
                {"label": "Emailed", "n": q("SELECT COUNT(*) FROM messages WHERE audience=? AND step=1 AND status='sent'"
                                            " AND sent_at>=?", aud, week)},
                {"label": "Replied", "n": q("SELECT COUNT(*) FROM replies WHERE audience=? AND kind='replied'"
                                            " AND received_at>=?", aud, week)},
            ]
        return {
            "week_sent": q("SELECT COUNT(*) FROM messages WHERE step=1 AND status='sent' AND sent_at>=?", week),
            "week_followups": q("SELECT COUNT(*) FROM messages WHERE step>1 AND status='sent' AND sent_at>=?", week),
            "week_replies": q("SELECT COUNT(*) FROM replies WHERE kind='replied' AND received_at>=?", week),
            "bounce_rate": round(rate * 100, 1), "bounces": bounced, "sent_7d": sent,
            "opt_outs": q("SELECT COUNT(*) FROM replies WHERE kind='opted_out' AND received_at>=?", week),
            "places_used": db.api_count(c, "places"), "places_cap": cfg.get("places_monthly_cap", 900),
            "send_mode": cfg.get("send_mode", "draft"), "paused": db.kv_get(c, "paused"),
            "funnel": funnel,
        }

    @app.get("/api/replies", dependencies=[Depends(require)])
    def get_replies(c=Depends(conn)):
        rows = c.execute("SELECT r.*, l.name, l.audience, l.founder_first_name FROM replies r JOIN leads l USING (place_id)"
                         " WHERE r.kind='replied' AND r.handled=0 ORDER BY r.received_at DESC").fetchall()
        return [{"id": r["id"], "lead_id": r["place_id"], "lead": r["name"], "audience": r["audience"],
                 "from": r["from_addr"], "snippet": r["snippet"], "received_at": r["received_at"],
                 "gmail_link": report.gmail_link(sender, r["thread_id"])} for r in rows]

    @app.post("/api/replies/{reply_id}/handled", dependencies=[Depends(require)])
    def reply_handled(reply_id: int, c=Depends(conn)):
        c.execute("UPDATE replies SET handled=1 WHERE id=?", (reply_id,))
        c.commit()
        return {"ok": True}

    def draft_row(r) -> dict:
        return {"id": r["id"], "lead_id": r["place_id"], "lead": r["name"], "audience": r["audience"],
                "tier": r["tier"], "score": r["score"], "city": r["city"], "to": r["to_email"],
                "subject": r["subject"], "body": r["body"], "approval": r["approval"],
                "reasons": json.loads(r["reasons_json"] or "[]")}

    @app.get("/api/drafts", dependencies=[Depends(require)])
    def drafts(c=Depends(conn)):
        rows = c.execute("SELECT m.*, l.name, l.tier, l.score, l.city, l.reasons_json FROM messages m JOIN leads l"
                         " USING (place_id) WHERE m.step=1 AND m.approval='pending' AND m.status='draft'"
                         " ORDER BY l.score DESC").fetchall()
        return [draft_row(r) for r in rows]

    def decide(c, draft_id: int, approval: str):
        row = c.execute("SELECT * FROM messages WHERE id=? AND step=1", (draft_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such draft")
        if approval == "pending":
            decided = datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None
            if row["approval"] == "pending":
                return {"ok": True, "approval": "pending"}
            if not decided or (datetime.now(timezone.utc) - decided).total_seconds() > UNDO_SECONDS:
                raise HTTPException(409, "too late to undo (5 minutes)")
            if row["gmail_draft_id"] or row["status"] != "draft":
                raise HTTPException(409, "already in Gmail; delete it there")
        elif row["approval"] != "pending":
            raise HTTPException(409, f"already {row['approval']}")
        c.execute("UPDATE messages SET approval=?, decided_at=? WHERE id=?",
                  (approval, None if approval == "pending" else db.now_iso(), draft_id))
        c.execute("UPDATE leads SET crm_status=? WHERE place_id=?",
                  ("Lost" if approval == "skipped" else "Draft", row["place_id"]))
        c.commit()
        return {"ok": True, "approval": approval}

    @app.post("/api/drafts/{draft_id}/approve", dependencies=[Depends(require)])
    def approve(draft_id: int, c=Depends(conn)):
        return decide(c, draft_id, "approved")

    @app.post("/api/drafts/{draft_id}/skip", dependencies=[Depends(require)])
    def skip(draft_id: int, c=Depends(conn)):
        return decide(c, draft_id, "skipped")

    @app.post("/api/drafts/{draft_id}/reset", dependencies=[Depends(require)])
    def reset(draft_id: int, c=Depends(conn)):
        return decide(c, draft_id, "pending")

    @app.get("/api/leads", dependencies=[Depends(require)])
    def leads(q: str = "", audience: str = "", tier: str = "", status: str = "", c=Depends(conn)):
        sql, args = "SELECT * FROM leads WHERE 1=1", []
        if q:
            sql += " AND (name LIKE ? OR city LIKE ? OR email LIKE ? OR niche LIKE ?)"
            args += [f"%{q}%"] * 4
        if audience:
            sql += " AND audience=?"
            args.append(audience)
        if tier:
            sql += " AND tier=?"
            args.append(tier)
        if status:
            sql += " AND COALESCE(crm_status, '')=?" if status in STATUSES else " AND stage=?"
            args.append(status)
        sql += " ORDER BY COALESCE(score,-1) DESC, created_at DESC LIMIT 500"
        return [{"id": r["place_id"], "name": r["name"], "audience": r["audience"], "niche": r["niche"],
                 "city": r["city"], "tier": r["tier"], "score": r["score"], "stage": r["stage"],
                 "status": r["crm_status"], "email": r["email"], "website": r["website"],
                 "founder": " ".join(x for x in (r["founder_first_name"], r["founder_last_name"]) if x)}
                for r in c.execute(sql, args).fetchall()]

    @app.get("/api/leads/{lead_id}", dependencies=[Depends(require)])
    def lead(lead_id: str, c=Depends(conn)):
        r = c.execute("SELECT * FROM leads WHERE place_id=?", (lead_id,)).fetchone()
        if not r:
            raise HTTPException(404, "no such lead")
        f = c.execute("SELECT * FROM site_facts WHERE place_id=?", (lead_id,)).fetchone()
        o = c.execute("SELECT status FROM outcomes WHERE place_id=?", (lead_id,)).fetchone()
        msgs = c.execute("SELECT id, step, subject, body, status, approval, sent_at, to_email FROM messages"
                         " WHERE place_id=? ORDER BY step", (lead_id,)).fetchall()
        reps = c.execute("SELECT kind, snippet, received_at, thread_id FROM replies WHERE place_id=?"
                         " ORDER BY received_at", (lead_id,)).fetchall()
        lead = {k: r[k] for k in r.keys() if k not in ("directors_json", "reasons_json")}
        lead |= {"id": r["place_id"], "reasons": json.loads(r["reasons_json"] or "[]"),
                 "directors": json.loads(r["directors_json"] or "[]"), "outcome": o["status"] if o else None,
                 "facts": {k: f[k] for k in f.keys()} if f else {},
                 "messages": [dict(m) for m in msgs],
                 "replies": [dict(x) | {"gmail_link": report.gmail_link(sender, x["thread_id"])} for x in reps],
                 "statuses": STATUSES}
        return lead

    @app.post("/api/leads/{lead_id}/status", dependencies=[Depends(require)])
    async def set_status(lead_id: str, request: Request, c=Depends(conn)):
        status = str((await request.json()).get("status", ""))
        if status not in STATUSES:
            raise HTTPException(400, "unknown status")
        r = c.execute("SELECT * FROM leads WHERE place_id=?", (lead_id,)).fetchone()
        if not r:
            raise HTTPException(404, "no such lead")
        c.execute("UPDATE leads SET crm_status=? WHERE place_id=?", (status, lead_id))
        c.commit()
        if status in STOPS_SEQUENCE:
            db.set_outcome(c, lead_id, STOPS_SEQUENCE[status], r["audience"])
        if status == "Opted out" and r["email"]:
            db.suppress(c, r["email"], "opted out (dashboard)", r["audience"])
        return {"ok": True, "status": status}

    @app.get("/api/linkedin", dependencies=[Depends(require)])
    def linkedin(c=Depends(conn)):
        return report.linkedin_rows(c, date.today())

    return app
