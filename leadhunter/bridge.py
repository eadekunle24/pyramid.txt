"""Desktop app bridge: dashboard requests over stdin/stdout instead of a network port.

The app starts `python -m leadhunter bridge` and writes one JSON request per line:
    {"id": 1, "method": "GET", "path": "/api/summary", "body": null}
and reads one JSON answer per line:
    {"id": 1, "status": 200, "data": {...}}
Only /api/ paths are served. Nothing listens on the network.
"""
from __future__ import annotations

import json
import logging
import sys

log = logging.getLogger("leadhunter.bridge")


def handle(client, line: str) -> dict:
    try:
        req = json.loads(line)
    except json.JSONDecodeError:
        return {"id": None, "status": 400, "data": {"detail": "bad request"}}
    rid, method, path = req.get("id"), str(req.get("method", "GET")).upper(), str(req.get("path", ""))
    if not path.startswith("/api/") or method not in ("GET", "POST"):
        return {"id": rid, "status": 404, "data": {"detail": "not found"}}
    try:
        r = client.request(method, path, json=req.get("body"))
        try:
            data = r.json()
        except ValueError:
            data = None
        return {"id": rid, "status": r.status_code, "data": data}
    except Exception as e:  # keep the bridge alive whatever one request does
        log.exception("bridge request failed: %s %s", method, path)
        return {"id": rid, "status": 500, "data": {"detail": f"{type(e).__name__}: {e}"}}


def serve(cfg: dict, stdin=None, stdout=None, db_path=None) -> int:
    from fastapi.testclient import TestClient
    from leadhunter.server import create_app
    kwargs = {"cfg": cfg, "trusted": True, "password_hash": ""}
    if db_path is not None:
        kwargs["db_path"] = db_path
    client = TestClient(create_app(**kwargs))
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    stdout.write(json.dumps({"id": 0, "status": 200, "data": {"ready": True}}) + "\n")
    stdout.flush()
    for line in stdin:
        if line.strip():
            stdout.write(json.dumps(handle(client, line)) + "\n")
            stdout.flush()
    return 0
