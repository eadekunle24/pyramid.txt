"""Build the desktop app's files for publishing: index.html plus app/bundle.json.

The bundle carries the Python program; the installed app writes it to ~/LeadHunter and
updates it whenever a new version is published.  Usage: python deploy/build_app.py OUT_DIR
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = sorted(str(p.relative_to(ROOT)).replace("\\", "/") for p in (ROOT / "leadhunter").glob("*.py")) + [
    "requirements.txt", "config.yaml", ".env.example", "README.md", "SPEC.md"]


def build(out: Path) -> dict:
    files = {rel: (ROOT / rel).read_text(encoding="utf-8") for rel in FILES}
    blob = json.dumps(files, sort_keys=True).encode()
    bundle = {"version": hashlib.sha256(blob).hexdigest()[:12],
              "reqHash": hashlib.sha256(files["requirements.txt"].encode()).hexdigest()[:12],
              "files": files}
    (out / "app").mkdir(parents=True, exist_ok=True)
    (out / "app" / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
    shutil.copyfile(ROOT / "dashboard" / "index.html", out / "index.html")
    return bundle


if __name__ == "__main__":
    b = build(Path(sys.argv[1]))
    print(f"version {b['version']}, {len(b['files'])} files")
