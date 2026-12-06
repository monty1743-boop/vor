"""Strata HTTP API and the single-page workspace."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app import auth, db
from app.demo_data import SAMPLE_CONFIG, sample_job_id, sample_tweets
from app.ingest_playwright import (
    browser_lock,
    capture_allowed,
    login_block_reason,
    login_with_lock,
    run_job,
    session_summary,
)
from app.llm_triage import ollama_ready, run_triage
from app.pivot_wayback import parse_keywords, sweep_commoncrawl, sweep_wayback
from app.query_builder import build, external_dorks, keywords_from_config, parse_config
from app.settings import (
    JOB_COOLDOWN_SECONDS,
    MAX_LLM_TWEETS,
    MAX_RESULTS_LIMIT,
    MAX_WAYBACK_HANDLES,
    ROOT,
    SWEEP_COOLDOWN_SECONDS,
    hosted,
    valid_handle,
    valid_job_id,
    valid_model,
    valid_tweet_id,
)

logger = logging.getLogger("strata")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

STATIC = ROOT / "static"
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_tasks: set[asyncio.Task] = set()
_last_job: dict[str, float] = {}
_last_sweep: dict[str, float] = {}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    db.recover_interrupted()
    yield
    for task in list(_tasks):
        task.cancel()
    auth.shutdown()


app = FastAPI(
    title="Strata",
    version="1.0.0",
    docs_url=None if hosted() else "/docs",
    redoc_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def gate(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        if request.method in {"POST", "PUT", "PATCH"}:
            body = await request.body()
            if len(body) > 65_536:
                return JSONResponse(
                    {"detail": "That request is too large."},
                    status_code=413,
                    headers={"cache-control": "private, no-store"},
                )
        identity = await asyncio.to_thread(auth.identify, auth.header_map(request.headers))
        if not identity.get("verified") or not identity.get("sub"):
            return JSONResponse(
                {"detail": "Sign in required.", "reason": identity.get("reason") or "missing_header"},
                status_code=401,
                headers={"cache-control": "private, no-store"},
            )
        request.state.identity = identity
    response = await call_next(request)
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["referrer-policy"] = "no-referrer"
    response.headers["x-frame-options"] = "DENY"
    if path.startswith("/api/"):
        response.headers["cache-control"] = "private, no-store"
    return response


def owner_from(request: Request) -> str:
    identity = getattr(request.state, "identity", None) or {}
    if not identity.get("verified") or not identity.get("sub"):
        raise HTTPException(status_code=401, detail="Sign in required.")
    return auth.owner_key(identity)


def require_job(owner_key: str, job_id: str) -> dict:
    if not valid_job_id(job_id):
        raise HTTPException(status_code=404, detail="No such search.")
    job = db.get_job(owner_key, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="No such search.")
    return job


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)

    def _done(finished: asyncio.Task) -> None:
        _tasks.discard(finished)
        if finished.cancelled():
            return
        exc = finished.exception()
        if exc:
            logger.error("background task failed: %s", exc.__class__.__name__)

    task.add_done_callback(_done)


def cooled(bucket: dict[str, float], owner_key: str, seconds: float) -> bool:
    moment = time.monotonic()
    if moment - bucket.get(owner_key, 0.0) < seconds:
        return False
    bucket[owner_key] = moment
    return True


def read_filters(request: Request) -> db.Filters:
    params = request.query_params

    def text(name: str, limit: int) -> str:
        value = (params.get(name) or "").strip()
        if len(value) > limit:
            raise HTTPException(status_code=400, detail="That filter is too long.")
        return value

    mode = text("mode", 8) or "fts"
    if mode not in {"fts", "regex"}:
        mode = "fts"
    query = text("q", 200)
    if mode == "regex" and query:
        problem = db.validate_regex(query)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    handles: list[str] = []
    for part in re.split(r"[\s,]+", text("handle", 200)):
        handle = part.lstrip("@")
        if handle and valid_handle(handle):
            handles.append(handle)

    def day(name: str) -> str:
        value = text(name, 10)
        if value and not _DATE.fullmatch(value):
            raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD.")
        return value

    def whole(name: str) -> int | None:
        raw = text(name, 8)
        if not raw:
            return None
        if not raw.isdigit():
            raise HTTPException(status_code=400, detail="Counts have to be whole numbers.")
        return min(int(raw), 1_000_000)

    score_raw = text("min_llm_score", 8)
    min_score = None
    if score_raw:
        try:
            min_score = float(score_raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="The score filter has to be a number.") from exc
        if min_score != min_score or min_score in {float("inf"), float("-inf")}:
            raise HTTPException(status_code=400, detail="The score filter has to be a number.")
        min_score = max(0.0, min(5.0, min_score))

    sort = text("sort", 16) or "newest"
    if sort not in {"newest", "oldest", "replies", "likes", "llm"}:
        sort = "newest"
    limit_raw = text("limit", 8)
    offset_raw = text("offset", 8)
    limit = int(limit_raw) if limit_raw.isdigit() else 40
    offset = int(offset_raw) if offset_raw.isdigit() else 0
    conversation = text("conversation_id", 22)
    if conversation and not conversation.isdigit():
        raise HTTPException(status_code=400, detail="That thread id is not valid.")
    return db.Filters(
        q=query,
        mode=mode,
        handles=tuple(handles[:12]),
        bio_q=text("bio_q", 80),
        location_q=text("location_q", 80),
        date_from=day("date_from"),
        date_to=day("date_to"),
        conversation_id=conversation,
        min_replies=whole("min_replies"),
        min_likes=whole("min_likes"),
        min_llm_score=min_score,
        sort=sort,
        limit=max(1, min(limit, MAX_RESULTS_LIMIT)),
        offset=max(0, min(offset, 100_000)),
    )


def handle_list(value: object) -> list[str]:
    if isinstance(value, list):
        parts = [str(item) for item in value]
    elif isinstance(value, str):
        parts = re.split(r"[\s,]+", value)
    else:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for part in parts:
        handle = part.strip().lstrip("@")
        if not valid_handle(handle):
            continue
        key = handle.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(handle)
        if len(found) >= MAX_WAYBACK_HANDLES:
            break
    return found


def sweep_dates(job: dict, payload: dict) -> tuple[str, str]:
    config = job.get("config") or {}
    start = config.get("date_start") or ""
    end = config.get("date_end") or ""
    for key, slot in (("date_from", "start"), ("date_to", "end")):
        raw = payload.get(key)
        if isinstance(raw, str) and _DATE.fullmatch(raw):
            if slot == "start":
                start = raw
            else:
                end = raw
    return start, end


@app.get("/health")
def health() -> dict:
    return {"ok": True, "service": "strata"}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"cache-control": "no-store"})


@app.get("/api/me")
def me(request: Request) -> dict:
    return auth.public_viewer(request.state.identity)


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict:
    return session_summary(owner_from(request))


@app.post("/api/auth/login")
async def login(request: Request) -> dict:
    owner = owner_from(request)
    reason = login_block_reason()
    if reason:
        raise HTTPException(status_code=400, detail=reason)
    if browser_lock.locked():
        raise HTTPException(status_code=409, detail="The browser is busy with a capture. Stop it, then sign in.")
    try:
        await login_with_lock(owner)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("sign-in window failed")
        raise HTTPException(
            status_code=400,
            detail="The sign-in window could not open. Install Chromium with `playwright install chromium` and run this on a computer with a display.",
        ) from exc
    return session_summary(owner)


@app.post("/api/query/preview")
async def preview(payload: dict) -> dict:
    try:
        config = parse_config(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return build(config).to_dict()


@app.post("/api/jobs")
async def create_job(request: Request, payload: dict) -> dict:
    owner = owner_from(request)
    if not cooled(_last_job, owner, JOB_COOLDOWN_SECONDS):
        raise HTTPException(status_code=429, detail="Wait a moment before starting another search.")
    if db.count_active_jobs() >= 1:
        raise HTTPException(status_code=409, detail="A capture is already running on this machine.")
    try:
        config = parse_config(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    built = build(config)
    if built.errors:
        raise HTTPException(status_code=400, detail=built.errors[0])
    if not capture_allowed():
        raise HTTPException(
            status_code=409,
            detail="Capture runs on a machine you host, with your own X session.",
        )
    if not session_summary(owner)["signed_in"]:
        raise HTTPException(
            status_code=409,
            detail="No X session saved yet. Sign in on this machine, or load the sample corpus.",
        )
    job_id = secrets.token_hex(8)
    db.create_job(owner, job_id, config, built.query, len(built.chunks), status="running")
    spawn(run_job(job_id, owner))
    job = db.get_job(owner, job_id)
    if not job:
        raise HTTPException(status_code=500, detail="The search could not be saved.")
    return job


@app.get("/api/jobs")
def jobs(request: Request) -> dict:
    return {"jobs": db.list_jobs(owner_from(request))}


@app.get("/api/jobs/{job_id}/status")
def job_status(job_id: str, request: Request) -> dict:
    return require_job(owner_from(request), job_id)


@app.post("/api/jobs/{job_id}/pause")
def pause_job(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    job = require_job(owner, job_id)
    if job["status"] != "running":
        raise HTTPException(status_code=409, detail="That search is not running.")
    db.update_job(owner, job_id, status="paused", current_label="Paused. It finishes the current scroll, then waits.")
    return require_job(owner, job_id)


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    job = require_job(owner, job_id)
    if job["status"] != "paused":
        raise HTTPException(status_code=409, detail="That search is not paused.")
    db.update_job(owner, job_id, status="running", current_label="Resuming")
    return require_job(owner, job_id)


@app.post("/api/jobs/{job_id}/stop")
def stop_job(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    job = require_job(owner, job_id)
    if job["status"] not in {"running", "paused"}:
        raise HTTPException(status_code=409, detail="That search is already finished.")
    db.update_job(owner, job_id, status="completed", current_label="Stopped. Kept the tweets captured so far.")
    return require_job(owner, job_id)


@app.delete("/api/jobs/{job_id}")
def remove_job(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    job = require_job(owner, job_id)
    if job["status"] in {"running", "paused"}:
        db.update_job(owner, job_id, status="completed", current_label="Stopped")
    if not db.delete_job(owner, job_id):
        raise HTTPException(status_code=404, detail="No such search.")
    return {"deleted": job_id}


@app.get("/api/jobs/{job_id}/results")
def results(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    require_job(owner, job_id)
    return db.query_tweets(owner, job_id, read_filters(request))


@app.get("/api/jobs/{job_id}/tweets/{tweet_id}")
def tweet_detail(job_id: str, tweet_id: str, request: Request) -> dict:
    owner = owner_from(request)
    require_job(owner, job_id)
    if not valid_tweet_id(tweet_id):
        raise HTTPException(status_code=404, detail="No such tweet.")
    tweet = db.get_tweet(owner, job_id, tweet_id)
    if not tweet:
        raise HTTPException(status_code=404, detail="No such tweet.")
    return tweet


@app.get("/api/jobs/{job_id}/export")
def export(job_id: str, request: Request, format: str = "csv") -> Response:
    owner = owner_from(request)
    require_job(owner, job_id)
    filters = read_filters(request)
    if format == "handles":
        names = db.matching_handles(owner, job_id, filters)
        body = ("\n".join(names) + ("\n" if names else "")).encode("utf-8")
        media = "text/plain; charset=utf-8"
        filename = f"strata-{job_id}-handles.txt"
    elif format == "jsonl":
        rows = db.query_tweets(owner, job_id, filters, export=True)["tweets"]
        lines = [json.dumps(row, ensure_ascii=False) for row in rows]
        body = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
        media = "application/x-ndjson; charset=utf-8"
        filename = f"strata-{job_id}.jsonl"
    elif format == "csv":
        rows = db.query_tweets(owner, job_id, filters, export=True)["tweets"]
        fields = [
            "tweet_id", "created_at", "user_handle", "user_name", "text",
            "conversation_id", "in_reply_to_screen_name", "user_location", "user_bio",
            "reply_count", "like_count", "retweet_count", "llm_score", "llm_reason", "llm_scorer",
        ]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        body = ("\ufeff" + buffer.getvalue()).encode("utf-8")
        media = "text/csv; charset=utf-8"
        filename = f"strata-{job_id}.csv"
    else:
        raise HTTPException(status_code=400, detail="Export format must be csv, jsonl, or handles.")
    return Response(
        content=body,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/jobs/{job_id}/llm-filter")
async def llm_filter(job_id: str, request: Request, payload: dict) -> dict:
    owner = owner_from(request)
    require_job(owner, job_id)
    if db.llm_busy(owner):
        raise HTTPException(status_code=409, detail="A scoring pass is already running.")
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not 4 <= len(prompt.strip()) <= 1500:
        raise HTTPException(status_code=400, detail="Write a scoring prompt between 4 and 1500 characters.")
    model = payload.get("model") or "llama3.2"
    if not isinstance(model, str) or not valid_model(model):
        raise HTTPException(status_code=400, detail="That model name is not allowed.")
    fallback = payload.get("lexical_fallback", True)
    if not isinstance(fallback, bool):
        raise HTTPException(status_code=400, detail="lexical_fallback must be true or false.")
    raw_ids = payload.get("tweet_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="No tweets in this cut to score.")
    tweet_ids: list[str] = []
    for item in raw_ids:
        if isinstance(item, str) and valid_tweet_id(item) and item not in tweet_ids:
            tweet_ids.append(item)
        if len(tweet_ids) >= MAX_LLM_TWEETS:
            break
    if not tweet_ids:
        raise HTTPException(status_code=400, detail="No tweets in this cut to score.")
    spawn(run_triage(owner, job_id, prompt.strip(), model, tweet_ids, fallback))
    return {"status": "running", "total": len(tweet_ids), "capped": len(raw_ids) > len(tweet_ids)}


@app.get("/api/jobs/{job_id}/llm-filter/status")
def llm_status(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    require_job(owner, job_id)
    latest = db.latest_llm(owner, job_id)
    return latest or {"status": "idle"}


@app.get("/api/llm/health")
async def llm_health(request: Request) -> dict:
    owner_from(request)
    return {"ok": await ollama_ready()}


@app.post("/api/jobs/{job_id}/pivot/wayback")
async def wayback(job_id: str, request: Request, payload: dict) -> dict:
    return await _start_sweep(job_id, request, payload, "wayback")


@app.post("/api/jobs/{job_id}/pivot/commoncrawl")
async def commoncrawl(job_id: str, request: Request, payload: dict) -> dict:
    return await _start_sweep(job_id, request, payload, "commoncrawl")


async def _start_sweep(job_id: str, request: Request, payload: dict, source: str) -> dict:
    owner = owner_from(request)
    job = require_job(owner, job_id)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="The sweep body has to be an object.")
    if db.archive_busy(owner):
        raise HTTPException(status_code=409, detail="An archive sweep is already running.")
    if not cooled(_last_sweep, owner, SWEEP_COOLDOWN_SECONDS):
        raise HTTPException(status_code=429, detail="Wait a moment before sweeping again.")
    handles = handle_list(payload.get("handles"))
    if not handles:
        raise HTTPException(status_code=400, detail="This cut has no handles to sweep.")
    start, end = sweep_dates(job, payload)
    if source == "wayback":
        keywords = parse_keywords(payload.get("keywords") if isinstance(payload.get("keywords"), str) else "")
        scan = payload.get("scan_html") is True and bool(keywords)
        spawn(sweep_wayback(owner, job_id, handles, start, end, keywords, scan))
    else:
        spawn(sweep_commoncrawl(owner, job_id, handles, start, end))
    return {"status": "running", "source": source, "handles": handles}


@app.get("/api/jobs/{job_id}/pivot/status")
def pivot_status(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    require_job(owner, job_id)
    return db.archive_status(owner, job_id)


@app.get("/api/jobs/{job_id}/dorks")
def dorks(job_id: str, request: Request) -> dict:
    owner = owner_from(request)
    job = require_job(owner, job_id)
    filters = read_filters(request)
    draft = request.query_params.get("handles")
    if draft is not None and draft.strip():
        handles = handle_list(draft)
        total = len(handles)
    else:
        found = db.matching_handles(owner, job_id, filters)
        total = len(found)
        handles = found[:8]
    config = job.get("config") or {}
    start = filters.date_from or config.get("date_start") or ""
    end = filters.date_to or config.get("date_end") or ""
    return external_dorks(handles, keywords_from_config(config), start, end, total_handles=total)


@app.post("/api/demo/seed")
def seed_demo(request: Request) -> dict:
    owner = owner_from(request)
    config = parse_config(SAMPLE_CONFIG)
    built = build(config)
    job_id = sample_job_id(owner)
    db.delete_job(owner, job_id)
    db.create_job(
        owner,
        job_id,
        config,
        built.query,
        len(built.chunks),
        sample=True,
        status="completed",
    )
    db.insert_tweets(owner, job_id, sample_tweets())
    db.update_job(
        owner,
        job_id,
        status="completed",
        chunks_done=len(built.chunks),
        tweets_captured=db.count_tweets(owner, job_id),
        current_label="Sample corpus",
        error=None,
    )
    job = db.get_job(owner, job_id)
    if not job:
        raise HTTPException(status_code=500, detail="The sample corpus could not be saved.")
    return job


app.mount("/static", StaticFiles(directory=STATIC), name="static")


def main() -> None:
    import os
    import uvicorn

    port = int(os.environ.get("PORT", "8741"))
    uvicorn.run("app.main:app", host="127.0.0.1", port=port, reload=False)


if __name__ == "__main__":
    main()
