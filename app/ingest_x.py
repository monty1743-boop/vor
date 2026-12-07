"""Chunked full-archive capture through the X API.

Each date window is one search against https://api.x.com/2/tweets/search/all.
The bearer token comes from X_BEARER. Requests are not followed off
that host. If the token is rejected, the job stops.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone

import httpx

from app import db
from app.query_builder import build, parse_config, to_api_query
from app.settings import (
    MAX_PAGES_PER_CHUNK,
    MAX_TWEETS_PER_CHUNK,
    X_MIN_INTERVAL,
    X_PAGE_SIZE,
    hosted,
    x_bearer,
)

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

logger = logging.getLogger("vor.ingest")

SEARCH_URL = "https://api.x.com/2/tweets/search/all"
MIN_INTERVAL = X_MIN_INTERVAL

_TWEET_FIELDS = ",".join(
    (
        "id",
        "text",
        "created_at",
        "author_id",
        "conversation_id",
        "in_reply_to_user_id",
        "lang",
        "public_metrics",
        "note_tweet",
        "attachments",
        "entities",
    )
)
_EXPANSIONS = "author_id,attachments.media_keys,in_reply_to_user_id"
_USER_FIELDS = "id,name,username,description,location"
_MEDIA_FIELDS = "media_key,type"
_SECRET = re.compile(r"(auth_token|ct0|cookie)=([^&\s]+)", re.IGNORECASE)

capture_lock = asyncio.Lock()
_next_allowed = 0.0


class XAuthError(Exception):
    pass


class XPlanError(Exception):
    pass


def scrub(message: str) -> str:
    cleaned = message or ""
    token = x_bearer()
    if len(token) >= 20:
        cleaned = cleaned.replace(token, "***")
    cleaned = _SECRET.sub(r"\1=***", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:240]


def backoff_seconds(attempt: int) -> float:
    return min(120.0, 30.0 * (2 ** max(0, attempt - 1)))


def capture_allowed() -> bool:
    return not hosted()


def session_summary(_owner_key: str) -> dict:
    ready = bool(x_bearer())
    return {"signed_in": ready, "configured": ready, "saved_at": None}


def parse_search_page(payload: object) -> tuple[list[dict], str | None]:
    if not isinstance(payload, dict):
        return [], None
    includes = payload.get("includes") if isinstance(payload.get("includes"), dict) else {}
    users: dict[str, dict] = {}
    for user in includes.get("users") or []:
        if isinstance(user, dict) and user.get("id") is not None:
            users[str(user["id"])] = user
    tweets: list[dict] = []
    seen: set[str] = set()
    data = payload.get("data")
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            tweet = _as_tweet(item, users)
            if not tweet or tweet["tweet_id"] in seen:
                continue
            seen.add(tweet["tweet_id"])
            tweets.append(tweet)
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    return tweets, _page_token(meta.get("next_token") if isinstance(meta, dict) else None)


def api_error_message(payload: dict) -> str | None:
    errors = payload.get("errors")
    if not isinstance(errors, list) or not errors:
        return None
    first = errors[0]
    if isinstance(first, dict):
        for key in ("message", "title", "detail"):
            value = first.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:180]
    return "The X API rejected this window."


async def acquire_capture() -> bool:
    try:
        await asyncio.wait_for(capture_lock.acquire(), 0.05)
    except asyncio.TimeoutError:
        return False
    return True


async def run_job(job_id: str, owner_key: str, *, collector=None) -> None:
    job = db.get_job(owner_key, job_id)
    if not job:
        return
    needs_lock = collector is None
    if needs_lock and not await acquire_capture():
        db.update_job(
            owner_key,
            job_id,
            status="error",
            error="Another capture is already running on this machine.",
        )
        return
    try:
        await _execute_job(job_id, owner_key, collector)
    finally:
        if needs_lock:
            capture_lock.release()


async def _execute_job(job_id: str, owner_key: str, collector) -> None:
    job = db.get_job(owner_key, job_id)
    if not job:
        return
    try:
        config = parse_config(job.get("config") or {})
        built = build(config)
        if built.errors:
            db.update_job(owner_key, job_id, status="error", error=built.errors[0], current_label="Not started")
            return
        db.update_job(
            owner_key,
            job_id,
            status="running",
            chunks_total=len(built.chunks),
            chunks_done=0,
            error=None,
            current_label="Starting",
        )
        if collector is None:
            if not capture_allowed():
                db.update_job(
                    owner_key,
                    job_id,
                    status="error",
                    error="Capture runs on a machine you host, with your own X API bearer token.",
                )
                return
            if not x_bearer():
                db.update_job(
                    owner_key,
                    job_id,
                    status="error",
                    error="No X API bearer token yet. Set X_BEARER in systems.env.",
                )
                return
        failures: list[str] = []
        for index, chunk in enumerate(built.chunks):
            status = await checkpoint(owner_key, job_id)
            if status != "running":
                return
            db.update_job(
                owner_key,
                job_id,
                current_label=f"Window {index + 1} of {len(built.chunks)} · {chunk.label}",
            )
            try:
                if collector is not None:
                    found = await collector(chunk.query)
                else:
                    found = await search_query(
                        chunk.query,
                        owner_key,
                        job_id,
                        start=chunk.since,
                        end=chunk.until,
                    )
            except (XAuthError, XPlanError) as exc:
                db.update_job(
                    owner_key,
                    job_id,
                    status="error",
                    error=str(exc),
                    chunks_done=index,
                )
                return
            except Exception as exc:
                detail = scrub(str(exc)) or exc.__class__.__name__
                logger.warning("window failed: %s", detail)
                failures.append(chunk.label)
                db.update_job(owner_key, job_id, error=scrub(f"{chunk.label}: {detail}"))
                found = []
            db.insert_tweets(owner_key, job_id, found or [])
            db.update_job(
                owner_key,
                job_id,
                chunks_done=index + 1,
                tweets_captured=db.count_tweets(owner_key, job_id),
            )
        note = None
        if failures:
            note = "Some windows failed: " + ", ".join(failures[:4])
        db.finish_if_running(
            owner_key,
            job_id,
            status="completed",
            current_label="Finished",
            error=note,
            tweets_captured=db.count_tweets(owner_key, job_id),
        )
    except Exception:
        logger.exception("job failed")
        db.finish_if_running(
            owner_key,
            job_id,
            status="error",
            error="The capture stopped unexpectedly.",
        )


async def checkpoint(owner_key: str, job_id: str) -> str:
    while True:
        job = await asyncio.to_thread(db.get_job, owner_key, job_id)
        if not job:
            return "missing"
        if job["status"] == "paused":
            await asyncio.sleep(0.2)
            continue
        return job["status"]


async def search_query(
    query: str,
    owner_key: str,
    job_id: str,
    *,
    start: str = "",
    end: str = "",
) -> list[dict]:
    token = x_bearer()
    if not token:
        raise XAuthError("No X API bearer token yet. Set X_BEARER in systems.env.")
    prepared = to_api_query(query)
    if not prepared:
        return []
    start_time, end_time = _window_times(start, end)
    captured: list[dict] = []
    seen: set[str] = set()
    page_token: str | None = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(45.0), follow_redirects=False) as client:
        for _ in range(MAX_PAGES_PER_CHUNK):
            status = await checkpoint(owner_key, job_id)
            if status != "running":
                break
            payload = await _get_json(
                client,
                _params(prepared, page_token, start_time, end_time),
                token,
            )
            message = api_error_message(payload)
            if message and not payload.get("data"):
                raise RuntimeError(scrub(message))
            tweets, page_token = parse_search_page(payload)
            for tweet in tweets:
                if tweet["tweet_id"] in seen:
                    continue
                seen.add(tweet["tweet_id"])
                captured.append(tweet)
                if len(captured) >= MAX_TWEETS_PER_CHUNK:
                    return captured
            if not page_token:
                break
    return captured


async def _get_json(client: httpx.AsyncClient, params: dict, token: str) -> dict:
    attempt = 0
    while True:
        attempt += 1
        await _pace()
        response = await client.get(
            SEARCH_URL,
            params=params,
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code == 429 and attempt <= 3:
            await asyncio.sleep(_retry_delay(response, attempt))
            continue
        if 300 <= response.status_code < 400:
            raise RuntimeError("The X API redirected, so the request was stopped.")
        if response.status_code == 401:
            raise XAuthError("The X API rejected the bearer token. Check X_BEARER in systems.env.")
        if response.status_code == 403:
            raise XPlanError("This X API access cannot run full-archive search.")
        if response.status_code != 200:
            raise RuntimeError(scrub(_failure_text(response)))
        try:
            payload = response.json()
        except Exception as exc:
            raise RuntimeError("The X API returned a response that was not JSON.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("The X API returned an unexpected response.")
        return payload


def _window_times(start: str, end: str) -> tuple[str, str]:
    """Inclusive start date and exclusive end date become API timestamps.

    since: and until: are not available on this X product. end_time is
    exclusive, which matches the window's until date.
    """
    if not _DAY.fullmatch(start or "") or not _DAY.fullmatch(end or ""):
        return "", ""
    return f"{start}T00:00:00Z", f"{end}T00:00:00Z"


def _params(
    query: str,
    page_token: str | None,
    start_time: str = "",
    end_time: str = "",
) -> dict[str, str]:
    params = {
        "query": query,
        "max_results": str(X_PAGE_SIZE),
        "sort_order": "recency",
        "tweet.fields": _TWEET_FIELDS,
        "expansions": _EXPANSIONS,
        "user.fields": _USER_FIELDS,
        "media.fields": _MEDIA_FIELDS,
    }
    if start_time:
        params["start_time"] = start_time
    if end_time:
        params["end_time"] = end_time
    if page_token:
        params["next_token"] = page_token
    return params


def _failure_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:
        return f"X API returned {response.status_code}"
    if isinstance(payload, dict):
        message = api_error_message(payload)
        if message:
            return message
    return f"X API returned {response.status_code}"


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    raw = response.headers.get("retry-after", "")
    try:
        delay = float(raw)
    except ValueError:
        delay = backoff_seconds(attempt)
    return min(120.0, max(1.0, delay))


async def _pace() -> None:
    global _next_allowed
    wait = _next_allowed - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    _next_allowed = time.monotonic() + MIN_INTERVAL


def _as_tweet(item: dict, users: dict[str, dict]) -> dict | None:
    tweet_id = str(item.get("id") or "")
    if not tweet_id.isdigit():
        return None
    text = _text(item)
    if text is None:
        return None
    author = users.get(str(item.get("author_id") or ""), {})
    reply_user = users.get(str(item.get("in_reply_to_user_id") or ""), {})
    metrics = item.get("public_metrics") if isinstance(item.get("public_metrics"), dict) else {}
    raw = json.dumps(item, ensure_ascii=False, default=str, separators=(",", ":"))
    if len(raw) > 300_000:
        raw = '{"truncated":true}'
    return {
        "tweet_id": tweet_id,
        "created_at": _created(item.get("created_at")),
        "text": text[:30_000],
        "conversation_id": str(item.get("conversation_id") or tweet_id),
        "in_reply_to_screen_name": _username(reply_user),
        "user_handle": (_username(author) or "")[:15],
        "user_name": str(author.get("name") or "")[:80],
        "user_location": str(author.get("location") or "")[:120],
        "user_bio": str(author.get("description") or "")[:300],
        "reply_count": _count(metrics, "reply_count"),
        "retweet_count": _count(metrics, "retweet_count"),
        "like_count": _count(metrics, "like_count"),
        "quote_count": _count(metrics, "quote_count"),
        "lang": str(item.get("lang") or "")[:12],
        "has_media": _has_media(item),
        "raw_json": raw,
    }


def _text(item: dict) -> str | None:
    note = item.get("note_tweet")
    if isinstance(note, dict) and isinstance(note.get("text"), str) and note["text"].strip():
        return note["text"]
    if isinstance(item.get("text"), str):
        return item["text"]
    return None


def _username(user: dict) -> str | None:
    name = user.get("username")
    if isinstance(name, str) and name:
        return name[:15]
    return None


def _has_media(item: dict) -> bool:
    attachments = item.get("attachments") if isinstance(item.get("attachments"), dict) else {}
    keys = attachments.get("media_keys")
    if isinstance(keys, list) and any(str(key) for key in keys):
        return True
    entities = item.get("entities") if isinstance(item.get("entities"), dict) else {}
    return bool(entities.get("media"))


def _created(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _count(metrics: dict, key: str) -> int:
    try:
        return max(0, int(metrics.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _page_token(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not value or len(value) > 2000 or any(char.isspace() for char in value):
        return None
    return value
