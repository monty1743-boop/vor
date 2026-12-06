"""Paths and caps. Limits are what keep a local capture polite."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent

MAX_CHUNKS = 400
MAX_RANGE_DAYS = 366 * 12
MAX_TWEETS_PER_CHUNK = 350
MAX_SCROLLS_PER_CHUNK = 35
SCROLL_DELAY_RANGE = (2.1, 3.2)
MAX_WAYBACK_HANDLES = 12
MAX_CDX_ROWS = 20
MAX_HTML_SCANS = 5
MAX_HTML_BYTES = 800_000
MAX_CC_INDEXES = 3
MAX_LLM_TWEETS = 30
MAX_EXPORT_ROWS = 20_000
MAX_RESULTS_LIMIT = 80
MAX_QUERY_CHARS = 1800
SWEEP_COOLDOWN_SECONDS = 8
JOB_COOLDOWN_SECONDS = 2

_JOB_ID = re.compile(r"^[a-z0-9-]{4,40}$")
_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_TWEET_ID = re.compile(r"^\d{1,22}$")
_MODEL = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


def data_dir() -> Path:
    return Path(os.environ.get("STRATA_DATA_DIR", ROOT))


def db_path() -> Path:
    override = os.environ.get("STRATA_DB")
    if override:
        return Path(override)
    return data_dir() / "search_app.db"


def session_file(owner_key: str) -> Path:
    """Playwright storage state. STRATA_X_SESSION is set in systems.env at deploy time."""
    configured = os.environ.get("STRATA_X_SESSION", "").strip()
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            return data_dir() / path
        return path
    if owner_key.endswith(":user:dev") or owner_key.endswith(":local"):
        return data_dir() / "x_session.json"
    digest = hashlib.sha256(owner_key.encode()).hexdigest()[:24]
    return data_dir() / "data" / "sessions" / f"{digest}.json"


def identity_bridge_script() -> Path:
    return ROOT / "cursor" / "identity_bridge.mjs"


def valid_job_id(value: str) -> bool:
    return bool(_JOB_ID.fullmatch(value or ""))


def valid_handle(value: str) -> bool:
    return bool(_HANDLE.fullmatch(value or ""))


def valid_tweet_id(value: str) -> bool:
    return bool(_TWEET_ID.fullmatch(value or ""))


def valid_model(value: str) -> bool:
    return bool(_MODEL.fullmatch(value or ""))


def ollama_enabled() -> bool:
    return bool(os.environ.get("OLLAMA_HOST", "").strip())


def ollama_host() -> str:
    """Loopback, or host.docker.internal inside the container. A request cannot choose this."""
    fallback = "http://127.0.0.1:11434"
    raw = os.environ.get("OLLAMA_HOST", "").strip().rstrip("/") or fallback
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    allowed = {"127.0.0.1", "localhost", "::1"}
    if os.environ.get("STRATA_IN_DOCKER") == "1":
        allowed.add("host.docker.internal")
    if parts.scheme not in {"http", "https"} or host not in allowed:
        return fallback
    if parts.port is not None and not (1 <= parts.port <= 65535):
        return fallback
    if parts.username or parts.password:
        return fallback
    return raw


def hosted() -> bool:
    return bool(os.environ.get("CURSOR_APP_ID", "").strip() or os.environ.get("VERCEL", "").strip())
