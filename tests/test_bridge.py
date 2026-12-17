import io
import json

from leadhunter import db
from leadhunter.bridge import serve
from leadhunter.server import create_app
from fastapi.testclient import TestClient


def run(tmp_path, *reqs):
    path = tmp_path / "t.db"
    db.connect(path).close()
    out = io.StringIO()
    serve({"places_monthly_cap": 900}, stdin=io.StringIO("".join(json.dumps(r) + "\n" for r in reqs)),
          stdout=out, db_path=path)
    return [json.loads(l) for l in out.getvalue().splitlines()]


def test_bridge_answers_api_without_login(tmp_path):
    lines = run(tmp_path, {"id": 1, "method": "GET", "path": "/api/summary"},
                {"id": 2, "method": "GET", "path": "/api/drafts"})
    assert lines[0]["data"] == {"ready": True}
    assert lines[1]["id"] == 1 and lines[1]["status"] == 200 and "funnel" in lines[1]["data"]
    assert lines[2]["data"] == []


def test_bridge_refuses_non_api_paths_and_bad_json(tmp_path):
    path = tmp_path / "t.db"
    db.connect(path).close()
    out = io.StringIO()
    serve({}, stdin=io.StringIO('not json\n{"id": 5, "method": "GET", "path": "/login"}\n'), stdout=out, db_path=path)
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert lines[1]["status"] == 400 and lines[2] == {"id": 5, "status": 404, "data": {"detail": "not found"}}


def test_untrusted_server_still_needs_login(tmp_path):
    path = tmp_path / "t.db"
    db.connect(path).close()
    c = TestClient(create_app(db_path=path, password_hash="", cfg={}))
    assert c.get("/api/summary").status_code == 401
