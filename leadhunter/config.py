"""Loads config.yaml and .env. Secrets come only from the environment."""
from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
EXPORTS_DIR = ROOT / "exports"
DB_PATH = DATA_DIR / "leadhunter.db"

log = logging.getLogger("leadhunter")


def load_config(path: Path | None = None) -> dict:
    path = path or ROOT / "config.yaml"
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_env() -> None:
    env_path = ROOT / ".env"
    if env_path.exists():
        if os.name == "nt":  # Windows has no Unix permission bits; the file sits in the user's own folder
            load_dotenv(env_path)
            return
        mode = env_path.stat().st_mode & 0o777
        if mode & 0o077:
            log.warning(".env is readable by other users (mode %o). Run: chmod 600 .env", mode)
        load_dotenv(env_path)


def secret(name: str) -> str:
    """Return a secret from the environment, or exit with a clear message (never the value)."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is not set. Add it to .env (see .env.example).")
    return value
