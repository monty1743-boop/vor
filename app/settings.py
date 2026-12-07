"""Paths and caps. Limits are what keep a local capture polite."""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent

MAX_CHUNKS = 400
MAX_RANGE_DAYS = 366 * 12
MAX_TWEETS_PER_CHUNK = 350
MAX_PAGES_PER_CHUNK = 5
X_PAGE_SIZE = 100
X_MIN_INTERVAL = 1.05
MAX_WAYBACK_HANDLES = 12
MAX_CDX_ROWS = 20
MAX_HTML_SCANS = 5
MAX_HTML_BYTES = 800_000
MAX_CC_INDEXES = 3
MAX_CC_PAGES = 8
MAX_RECORD_HITS = 12
MAX_RECORD_BYTES = 1_500_000
MAX_PDF_TWEETS = 200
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


def in_docker() -> bool:
    """True inside a container. This copy runs in Docker, so no host flag is required."""
    return Path("/.dockerenv").is_file()


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", ROOT))


def db_path() -> Path:
    override = os.environ.get("DB_PATH")
    if override:
        return Path(override)
    return data_dir() / "search_app.db"


def x_bearer() -> str:
    """App-only bearer token from systems.env. A request cannot choose this."""
    raw = os.environ.get("X_BEARER", "").strip()
    if not raw or any(char.isspace() for char in raw) or len(raw) > 4096:
        return ""
    return raw


def x_api_configured() -> bool:
    return bool(x_bearer())


def optional_secret(name: str) -> str:
    """A token or session from systems.env. Empty means that source is skipped."""
    raw = os.environ.get(name, "").strip()
    if not raw or any(char.isspace() for char in raw) or len(raw) > 4096:
        return ""
    return raw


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
    if in_docker():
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
