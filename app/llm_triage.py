"""Score the current cut with Ollama, or with a visible word-overlap fallback.

Prompts go to loopback only. The fallback never claims to be a language model.
"""

from __future__ import annotations

import json
import logging
import re

import httpx

from app import db
from app.settings import ollama_enabled, ollama_host

logger = logging.getLogger("strata.llm")

_STOP = {
    "about", "after", "also", "and", "any", "are", "because", "been", "being",
    "between", "extract", "extracted", "entities", "entity", "from", "have",
    "into", "mention", "mentioned", "mentions", "only", "over", "relevant",
    "relevance", "score", "scores", "that", "their", "them", "then", "there",
    "these", "this", "those", "tweet", "tweets", "with", "your",
}


def lexical_score(prompt: str, tweet: dict) -> dict:
    terms = significant_terms(prompt)
    haystack = " ".join(
        [
            str(tweet.get("text") or ""),
            str(tweet.get("user_bio") or ""),
            str(tweet.get("user_location") or ""),
            str(tweet.get("user_handle") or ""),
        ]
    ).casefold()
    matched = [term for term in terms if term.casefold() in haystack]
    if not terms:
        score = 0
    else:
        score = round(len(matched) / min(len(terms), 6) * 5)
        score = max(0, min(5, int(score)))
    if matched:
        reason = "Word overlap only — Ollama was not used. Matched: " + ", ".join(matched[:6])
    else:
        reason = "Word overlap only — Ollama was not used. None of the prompt words appear in this tweet."
    return {"score": score, "reason": reason, "tags": matched[:6], "scorer": "lexical"}


def significant_terms(prompt: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9']{4,}", prompt or ""):
        key = word.casefold()
        if key in _STOP or key in seen:
            continue
        seen.add(key)
        found.append(word)
        if len(found) >= 8:
            break
    return found


def parse_model_json(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?", "", cleaned).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no json")
    data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, dict) or "score" not in data:
        raise ValueError("no score")
    score = int(data["score"])
    if score < 0 or score > 5:
        score = max(0, min(5, score))
    reason = str(data.get("reason") or "").strip()[:400]
    tags = data.get("tags") if isinstance(data.get("tags"), list) else []
    clean_tags = [str(tag).strip()[:40] for tag in tags if str(tag).strip()][:8]
    return {"score": score, "reason": reason or "No reason returned.", "tags": clean_tags}


async def ollama_ready() -> bool:
    if not ollama_enabled():
        return False
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(1.5)) as client:
            response = await client.get(ollama_host() + "/api/tags")
        return response.status_code == 200
    except httpx.HTTPError:
        return False


async def run_triage(
    owner_key: str,
    job_id: str,
    prompt: str,
    model: str,
    tweet_ids: list[str],
    lexical_fallback: bool,
) -> None:
    tweets = db.tweets_by_ids(owner_key, job_id, tweet_ids)
    import hashlib

    prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    run_id = db.create_llm_run(owner_key, job_id, prompt_hash, prompt, model, len(tweets))
    if run_id is None:
        return
    ready = await ollama_ready()
    if not ready and not lexical_fallback:
        db.update_llm_run(run_id, status="error", error="Ollama is not running on this machine.")
        return
    mode = "ollama" if ready else "lexical"
    db.update_llm_run(run_id, scorer=mode)
    try:
        for index, tweet in enumerate(tweets):
            if not db.get_job(owner_key, job_id):
                db.update_llm_run(run_id, status="error", error="The search was deleted.")
                return
            result = await _score_one(mode, model, prompt, tweet, lexical_fallback)
            db.save_annotation(
                owner_key,
                job_id,
                tweet["tweet_id"],
                prompt_hash,
                result["score"],
                {"scorer": result["scorer"], "tags": result["tags"]},
                result["reason"],
            )
            db.update_llm_run(run_id, done=index + 1, scorer=result["scorer"] if index == 0 else mode)
        db.update_llm_run(run_id, status="completed", done=len(tweets))
    except Exception:
        logger.exception("scoring failed")
        db.update_llm_run(run_id, status="error", error="Scoring stopped early.")


async def _score_one(mode: str, model: str, prompt: str, tweet: dict, lexical_fallback: bool) -> dict:
    if mode != "ollama":
        return lexical_score(prompt, tweet)
    try:
        return await _ollama_score(model, prompt, tweet)
    except Exception:
        if lexical_fallback:
            return lexical_score(prompt, tweet)
        return {
            "score": None,
            "reason": "The model did not answer for this tweet.",
            "tags": [],
            "scorer": "ollama",
        }


async def _ollama_score(model: str, prompt: str, tweet: dict) -> dict:
    payload = {
        "model": model,
        "stream": False,
        "format": "json",
        "prompt": _model_prompt(prompt, tweet),
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        response = await client.post(ollama_host() + "/api/generate", json=payload)
    if response.status_code != 200:
        raise RuntimeError("ollama status")
    body = response.json()
    parsed = parse_model_json(str(body.get("response") or ""))
    parsed["scorer"] = "ollama"
    return parsed


def _model_prompt(criterion: str, tweet: dict) -> str:
    handle = tweet.get("user_handle") or "unknown"
    location = tweet.get("user_location") or "an unknown place"
    bio = tweet.get("user_bio") or ""
    posted = tweet.get("created_at") or ""
    text = tweet.get("text") or ""
    return (
        "Score one tweet for a research filter. Reply with JSON only:\n"
        '{"score": <integer 0-5>, "reason": "<one sentence>", "tags": ["<short tag>"]}\n\n'
        f"Criterion:\n{criterion}\n\n"
        f"Tweet by @{handle} in {location}.\n"
        f"Bio: {bio}\n"
        f"Posted: {posted}\n"
        f"Text:\n{text}\n"
    )
