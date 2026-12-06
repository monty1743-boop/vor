"""Chunked SearchTimeline capture.

Opens the signed-in Latest search for each date window, reads the GraphQL
responses the page already asks for, and scrolls slowly. It does not rotate
proxies, disguise the browser, or solve challenges. If X shows a login wall,
the job stops and says the session expired.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import sys
from datetime import datetime, timezone
from urllib.parse import quote

from app import db
from app.query_builder import build, parse_config
from app.settings import MAX_SCROLLS_PER_CHUNK, MAX_TWEETS_PER_CHUNK, SCROLL_DELAY_RANGE, hosted

logger = logging.getLogger("strata.ingest")


class SessionExpired(Exception):
    pass


browser_lock = asyncio.Lock()


_TWITTER_TIME = "%a %b %d %H:%M:%S %z %Y"
_SECRET = re.compile(r"(auth_token|ct0|cookie)=([^&\s]+)", re.IGNORECASE)


def scrub(message: str) -> str:
    cleaned = _SECRET.sub(r"\1=***", message or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:240]


def backoff_seconds(attempt: int) -> float:
    return min(120.0, 30.0 * (2 ** max(0, attempt - 1)))


def capture_allowed() -> bool:
    return not hosted()


def chromium_args() -> list[str]:
    """The container drops privileges, so Chromium cannot use its sandbox there."""
    if os.environ.get("STRATA_IN_DOCKER") == "1":
        return ["--no-sandbox", "--disable-dev-shm-usage"]
    return []


def login_block_reason() -> str | None:
    if not capture_allowed():
        return (
            "Sign-in opens a browser on a computer you run yourself. "
            "This hosted copy can build queries, search the sample corpus, and pivot to public archives."
        )
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return (
            "This machine has no display, so a sign-in window cannot open. "
            "Use the sample corpus here, or run Strata on a computer with a screen."
        )
    return None


def parse_search_timeline(payload: object) -> tuple[list[dict], str | None]:
    tweets: list[dict] = []
    seen: set[str] = set()
    cursor = None
    for node in _walk(payload):
        if not isinstance(node, dict):
            continue
        if node.get("cursorType") == "Bottom" and node.get("value"):
            cursor = str(node["value"])
        tweet = _as_tweet(node)
        if not tweet or tweet["tweet_id"] in seen:
            continue
        seen.add(tweet["tweet_id"])
        tweets.append(tweet)
    return tweets, cursor


async def acquire_browser() -> bool:
    try:
        await asyncio.wait_for(browser_lock.acquire(), 0.05)
    except asyncio.TimeoutError:
        return False
    return True


async def login_with_lock(owner_key: str) -> None:
    if browser_lock.locked():
        raise RuntimeError("The browser is busy with a capture. Stop it, then sign in.")
    if not await acquire_browser():
        raise RuntimeError("The browser is busy with a capture. Stop it, then sign in.")
    try:
        await interactive_login(owner_key)
    finally:
        browser_lock.release()


async def run_job(job_id: str, owner_key: str, *, collector=None) -> None:
    job = db.get_job(owner_key, job_id)
    if not job:
        return
    needs_browser = collector is None
    if needs_browser and not await acquire_browser():
        db.update_job(
            owner_key,
            job_id,
            status="error",
            error="The browser is already in use. Stop the other capture and try again.",
        )
        return
    try:
        await _execute_job(job_id, owner_key, collector)
    finally:
        if needs_browser:
            browser_lock.release()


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
                    error="Capture runs on a machine you host, with your own X session.",
                )
                return
            from app.settings import session_file

            if not session_file(owner_key).is_file():
                db.update_job(
                    owner_key,
                    job_id,
                    status="error",
                    error="No X session file yet. Set STRATA_X_SESSION in systems.env when you inject the Playwright storage state.",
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
                    found = await _capture_with_browser(owner_key, chunk.query, job_id)
            except SessionExpired:
                db.update_job(
                    owner_key,
                    job_id,
                    status="error",
                    error="The X session expired. Sign in again on this machine.",
                    chunks_done=index,
                )
                return
            except Exception as exc:
                logger.exception("window failed")
                failures.append(chunk.label)
                db.update_job(owner_key, job_id, error=scrub(f"{chunk.label}: {exc.__class__.__name__}"))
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


async def interactive_login(owner_key: str) -> None:
    reason = login_block_reason()
    if reason:
        raise RuntimeError(reason)
    from app.settings import session_file

    path = session_file(owner_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=False, args=chromium_args())
            context = await browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-US")
            page = await context.new_page()
            await page.goto("https://x.com/i/flow/login", wait_until="domcontentloaded")
            try:
                await page.wait_for_url(re.compile(r"https://(x|twitter)\.com/home.*"), timeout=300_000)
            except Exception as exc:
                await browser.close()
                raise RuntimeError("Sign-in was not finished. The window closed before X reached Home.") from exc
            await context.storage_state(path=str(path))
            await browser.close()
    except RuntimeError:
        raise
    except Exception as exc:
        logger.exception("sign-in browser failed")
        raise RuntimeError(
            "The sign-in window could not open. Install Chromium with `playwright install chromium` and run this on a computer with a display."
        ) from exc
    os.chmod(path, 0o600)


def session_summary(owner_key: str) -> dict:
    from app.settings import session_file

    path = session_file(owner_key)
    configured = bool(os.environ.get("STRATA_X_SESSION", "").strip()) or path.is_file()
    summary = {
        "signed_in": False,
        "configured": configured,
        "saved_at": None,
    }
    if not path.is_file():
        return summary
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return summary
    cookies = data.get("cookies") if isinstance(data, dict) else None
    names = set()
    if isinstance(cookies, list):
        names = {cookie.get("name") for cookie in cookies if isinstance(cookie, dict)}
    summary["signed_in"] = "auth_token" in names
    stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
    summary["saved_at"] = stamp
    return summary


async def _capture_with_browser(owner_key: str, query: str, job_id: str) -> list[dict]:
    from app.settings import session_file
    from playwright.async_api import async_playwright

    path = session_file(owner_key)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, args=chromium_args())
        context = await browser.new_context(
            storage_state=str(path),
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        page = await context.new_page()

        async def _route(route) -> None:
            if route.request.resource_type in {"image", "media", "font"}:
                await route.abort()
            else:
                await route.continue_()

        await page.route("**/*", _route)
        found = await _scroll_query(page, query, owner_key, job_id)
        await browser.close()
        return found


async def _scroll_query(page, query: str, owner_key: str, job_id: str) -> list[dict]:
    captured: list[dict] = []
    seen: set[str] = set()
    rate_hits = 0

    async def on_response(response) -> None:
        nonlocal rate_hits
        url = response.url or ""
        if "SearchTimeline" not in url:
            return
        if response.status == 429:
            rate_hits += 1
            return
        if response.status != 200:
            return
        try:
            payload = await response.json()
        except Exception:
            return
        tweets, _cursor = parse_search_timeline(payload)
        for tweet in tweets:
            if tweet["tweet_id"] in seen:
                continue
            seen.add(tweet["tweet_id"])
            captured.append(tweet)

    page.on("response", on_response)
    target = "https://x.com/search?q=" + quote(query, safe="") + "&src=typed_query&f=live"
    try:
        await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
        await page.wait_for_timeout(1200)
        if await _logged_out(page):
            raise SessionExpired()
        stale = 0
        last = 0
        attempts = 0
        for _ in range(MAX_SCROLLS_PER_CHUNK):
            status = await checkpoint(owner_key, job_id)
            if status != "running":
                break
            if len(captured) >= MAX_TWEETS_PER_CHUNK:
                break
            if rate_hits:
                attempts += 1
                if attempts > 3:
                    break
                await page.wait_for_timeout(int(backoff_seconds(attempts) * 1000))
                rate_hits = 0
            await page.mouse.wheel(0, 3200)
            delay = random.uniform(*SCROLL_DELAY_RANGE)
            await page.wait_for_timeout(int(delay * 1000))
            if await _logged_out(page):
                raise SessionExpired()
            if len(captured) == last:
                stale += 1
                if stale >= 3:
                    break
            else:
                stale = 0
                last = len(captured)
    finally:
        page.remove_listener("response", on_response)
    return captured


async def _logged_out(page) -> bool:
    url = page.url or ""
    if "/login" in url or "/i/flow/login" in url:
        return True
    try:
        home = await page.query_selector('a[href="/home"], a[data-testid="AppTabBar_Home_Link"]')
        if home:
            return False
        login = await page.query_selector('a[href="/login"], a[data-testid="loginButton"]')
        return login is not None
    except Exception:
        return False


def _as_tweet(node: dict) -> dict | None:
    rest_id = node.get("rest_id")
    legacy = node.get("legacy")
    if not isinstance(rest_id, str) or not rest_id.isdigit() or not isinstance(legacy, dict):
        return None
    if "screen_name" in legacy and "full_text" not in legacy and "conversation_id_str" not in legacy:
        return None
    text = _text(node, legacy)
    if text is None:
        return None
    handle, name, bio, location = _user(node)
    created = _created(legacy.get("created_at"))
    raw = json.dumps(node, ensure_ascii=False, default=str, separators=(",", ":"))
    if len(raw) > 300_000:
        raw = '{"truncated":true}'
    entities = legacy.get("extended_entities") if isinstance(legacy.get("extended_entities"), dict) else {}
    if not entities and isinstance(legacy.get("entities"), dict):
        entities = legacy["entities"]
    return {
        "tweet_id": rest_id,
        "created_at": created,
        "text": text[:30_000],
        "conversation_id": str(legacy.get("conversation_id_str") or rest_id),
        "in_reply_to_screen_name": legacy.get("in_reply_to_screen_name") or None,
        "user_handle": handle[:15],
        "user_name": name[:80],
        "user_location": location[:120],
        "user_bio": bio[:300],
        "reply_count": _count(legacy, "reply_count"),
        "retweet_count": _count(legacy, "retweet_count"),
        "like_count": _count(legacy, "favorite_count"),
        "quote_count": _count(legacy, "quote_count"),
        "lang": str(legacy.get("lang") or "")[:12],
        "has_media": bool(isinstance(entities, dict) and entities.get("media")),
        "raw_json": raw,
    }


def _text(node: dict, legacy: dict) -> str | None:
    note = node.get("note_tweet")
    if isinstance(note, dict):
        result = note.get("note_tweet_results", {})
        if isinstance(result, dict):
            inner = result.get("result", {})
            if isinstance(inner, dict) and isinstance(inner.get("text"), str) and inner["text"].strip():
                return inner["text"]
    if isinstance(legacy.get("full_text"), str):
        return legacy["full_text"]
    if isinstance(legacy.get("text"), str) and "conversation_id_str" in legacy:
        return legacy["text"]
    return None


def _user(node: dict) -> tuple[str, str, str, str]:
    core = node.get("core") if isinstance(node.get("core"), dict) else {}
    user_results = core.get("user_results") if isinstance(core.get("user_results"), dict) else {}
    user = user_results.get("result") if isinstance(user_results.get("result"), dict) else {}
    if "legacy" not in user and isinstance(user.get("user"), dict):
        user = user["user"]
    legacy = user.get("legacy") if isinstance(user.get("legacy"), dict) else {}
    user_core = user.get("core") if isinstance(user.get("core"), dict) else {}
    handle = str(legacy.get("screen_name") or user_core.get("screen_name") or "")
    name = str(legacy.get("name") or user_core.get("name") or "")
    bio = str(legacy.get("description") or "")
    location = str(legacy.get("location") or "")
    return handle, name, bio, location


def _created(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.strptime(value, _TWITTER_TIME)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).isoformat()


def _count(legacy: dict, key: str) -> int:
    try:
        return max(0, int(legacy.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _walk(node: object):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)
