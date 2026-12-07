"""SQLite storage with FTS5 for narrowing inside a captured corpus.

Each job belongs to one viewer. Queries always carry that owner key, so one
signed-in person cannot read another's rows.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from app.settings import MAX_EXPORT_ROWS, MAX_RESULTS_LIMIT, db_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    owner_key TEXT NOT NULL,
    query_config_json TEXT NOT NULL,
    query_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    chunks_total INTEGER NOT NULL DEFAULT 0,
    chunks_done INTEGER NOT NULL DEFAULT 0,
    tweets_captured INTEGER NOT NULL DEFAULT 0,
    current_label TEXT,
    error TEXT,
    sample INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_key, created_at DESC);

CREATE TABLE IF NOT EXISTS tweets (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    tweet_id TEXT NOT NULL,
    created_at TEXT,
    text TEXT NOT NULL DEFAULT '',
    conversation_id TEXT,
    in_reply_to_screen_name TEXT,
    user_handle TEXT NOT NULL DEFAULT '',
    user_name TEXT,
    user_location TEXT,
    user_bio TEXT,
    reply_count INTEGER NOT NULL DEFAULT 0,
    retweet_count INTEGER NOT NULL DEFAULT 0,
    like_count INTEGER NOT NULL DEFAULT 0,
    quote_count INTEGER NOT NULL DEFAULT 0,
    lang TEXT,
    has_media INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT,
    PRIMARY KEY (job_id, tweet_id)
);
CREATE INDEX IF NOT EXISTS idx_tweets_created ON tweets(job_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tweets_handle ON tweets(job_id, user_handle);
CREATE INDEX IF NOT EXISTS idx_tweets_conversation ON tweets(job_id, conversation_id);

CREATE VIRTUAL TABLE IF NOT EXISTS tweets_fts USING fts5(
    text, user_handle, user_location, user_bio,
    content='tweets',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 1'
);

CREATE TRIGGER IF NOT EXISTS tweets_ai AFTER INSERT ON tweets BEGIN
    INSERT INTO tweets_fts(rowid, text, user_handle, user_location, user_bio)
    VALUES (
        new.rowid,
        COALESCE(new.text, ''),
        COALESCE(new.user_handle, ''),
        COALESCE(new.user_location, ''),
        COALESCE(new.user_bio, '')
    );
END;
CREATE TRIGGER IF NOT EXISTS tweets_ad AFTER DELETE ON tweets BEGIN
    INSERT INTO tweets_fts(tweets_fts, rowid, text, user_handle, user_location, user_bio)
    VALUES (
        'delete',
        old.rowid,
        COALESCE(old.text, ''),
        COALESCE(old.user_handle, ''),
        COALESCE(old.user_location, ''),
        COALESCE(old.user_bio, '')
    );
END;

CREATE TABLE IF NOT EXISTS llm_runs (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    prompt_hash TEXT NOT NULL,
    prompt TEXT NOT NULL,
    model TEXT,
    scorer TEXT,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_annotations (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    tweet_id TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    score REAL,
    tags_json TEXT,
    reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_id, tweet_id, prompt_hash)
);
CREATE TABLE IF NOT EXISTS archive_runs (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_hits (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    handle TEXT NOT NULL,
    source TEXT NOT NULL,
    timestamp TEXT,
    original_url TEXT,
    archive_url TEXT,
    matched_keywords TEXT,
    snippet TEXT
);
CREATE INDEX IF NOT EXISTS idx_hits_job ON archive_hits(job_id, source);
CREATE TABLE IF NOT EXISTS record_runs (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    query_text TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS record_hits (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    office TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    url TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_record_hits_job ON record_hits(job_id, kind);
"""

_JOB_FIELDS = {
    "status",
    "chunks_total",
    "chunks_done",
    "tweets_captured",
    "current_label",
    "error",
    "query_text",
    "sample",
}
_SORTS = {"newest", "oldest", "replies", "likes", "llm"}
_NESTED_REPEAT = re.compile(r"\([^)]*[+*][^)]*\)[+*{]")


@dataclass
class Filters:
    q: str = ""
    mode: str = "fts"
    handles: tuple[str, ...] = ()
    bio_q: str = ""
    location_q: str = ""
    date_from: str = ""
    date_to: str = ""
    conversation_id: str = ""
    min_replies: int | None = None
    min_likes: int | None = None
    min_llm_score: float | None = None
    sort: str = "newest"
    limit: int = 40
    offset: int = 0


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _regexp(expr: str | None, item: object) -> int:
    if item is None or not expr:
        return 0
    try:
        return 1 if re.search(expr, str(item), re.IGNORECASE) else 0
    except re.error:
        return 0


@contextmanager
def connection():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.create_function("REGEXP", 2, _regexp)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)


def recover_interrupted() -> None:
    stamp = now()
    with connection() as conn:
        conn.execute(
            """
            UPDATE jobs
               SET status='error',
                   error='The server stopped during this capture.',
                   updated_at=?
             WHERE status IN ('running', 'paused')
            """,
            (stamp,),
        )
        conn.execute(
            "UPDATE llm_runs SET status='error', error='The server stopped during scoring.' WHERE status='running'"
        )
        conn.execute(
            "UPDATE archive_runs SET status='error', message='The server stopped during this sweep.' WHERE status='running'"
        )
        conn.execute(
            "UPDATE record_runs SET status='error', message='The server stopped during this sweep.' WHERE status='running'"
        )


def create_job(
    owner_key: str,
    job_id: str,
    config: dict,
    query: str,
    chunks_total: int,
    *,
    sample: bool = False,
    status: str = "running",
) -> str:
    stamp = now()
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                id, owner_key, query_config_json, query_text, status,
                chunks_total, chunks_done, tweets_captured, current_label,
                error, sample, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, ?, ?, ?)
            """,
            (
                job_id,
                owner_key,
                json.dumps(config, ensure_ascii=False),
                query,
                status,
                chunks_total,
                "Sample corpus" if sample else "Queued",
                1 if sample else 0,
                stamp,
                stamp,
            ),
        )
    return job_id


def update_job(owner_key: str, job_id: str, **fields) -> None:
    unknown = set(fields) - _JOB_FIELDS
    if unknown:
        raise ValueError("Unknown job field.")
    if not fields:
        return
    columns = list(fields)
    assignments = ", ".join(f"{key} = ?" for key in columns)
    params = [fields[key] for key in columns]
    params.append(now())
    params.extend([job_id, owner_key])
    sql = f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ? AND owner_key = ?"
    with connection() as conn:
        conn.execute(sql, params)


def finish_if_running(owner_key: str, job_id: str, **fields) -> None:
    job = get_job(owner_key, job_id)
    if not job or job["status"] not in {"running", "paused"}:
        return
    update_job(owner_key, job_id, **fields)


def get_job(owner_key: str, job_id: str) -> dict | None:
    with connection() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE id = ? AND owner_key = ?",
            (job_id, owner_key),
        ).fetchone()
    return _job_dict(row) if row else None


def list_jobs(owner_key: str, limit: int = 30) -> list[dict]:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
             WHERE owner_key = ?
             ORDER BY created_at DESC
             LIMIT ?
            """,
            (owner_key, max(1, min(limit, 50))),
        ).fetchall()
    return [_job_dict(row) for row in rows]


def count_active_jobs() -> int:
    with connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('running', 'paused')"
        ).fetchone()
    return int(row["n"])


def delete_job(owner_key: str, job_id: str) -> bool:
    with connection() as conn:
        cur = conn.execute(
            "DELETE FROM jobs WHERE id = ? AND owner_key = ?",
            (job_id, owner_key),
        )
        return cur.rowcount > 0


def insert_tweets(owner_key: str, job_id: str, tweets: list[dict]) -> int:
    if not tweets:
        return 0
    with connection() as conn:
        owned = conn.execute(
            "SELECT 1 FROM jobs WHERE id = ? AND owner_key = ?",
            (job_id, owner_key),
        ).fetchone()
        if not owned:
            return 0
        before = conn.execute(
            "SELECT COUNT(*) AS n FROM tweets WHERE job_id = ?",
            (job_id,),
        ).fetchone()["n"]
        for tweet in tweets:
            raw = tweet.get("raw_json")
            if isinstance(raw, (dict, list)):
                raw = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
            if isinstance(raw, str) and len(raw) > 300_000:
                raw = '{"truncated":true}'
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tweets (
                        job_id, tweet_id, created_at, text, conversation_id,
                        in_reply_to_screen_name, user_handle, user_name,
                        user_location, user_bio, reply_count, retweet_count,
                        like_count, quote_count, lang, has_media, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        str(tweet.get("tweet_id") or ""),
                        tweet.get("created_at"),
                        tweet.get("text") or "",
                        tweet.get("conversation_id"),
                        tweet.get("in_reply_to_screen_name"),
                        tweet.get("user_handle") or "",
                        tweet.get("user_name") or "",
                        tweet.get("user_location") or "",
                        tweet.get("user_bio") or "",
                        int(tweet.get("reply_count") or 0),
                        int(tweet.get("retweet_count") or 0),
                        int(tweet.get("like_count") or 0),
                        int(tweet.get("quote_count") or 0),
                        tweet.get("lang") or "",
                        1 if tweet.get("has_media") else 0,
                        raw,
                    ),
                )
            except sqlite3.IntegrityError:
                continue
        after = conn.execute(
            "SELECT COUNT(*) AS n FROM tweets WHERE job_id = ?",
            (job_id,),
        ).fetchone()["n"]
    return int(after - before)


def count_tweets(owner_key: str, job_id: str) -> int:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n
              FROM tweets t JOIN jobs j ON j.id = t.job_id
             WHERE t.job_id = ? AND j.owner_key = ?
            """,
            (job_id, owner_key),
        ).fetchone()
    return int(row["n"])


def query_tweets(owner_key: str, job_id: str, filters: Filters, *, export: bool = False) -> dict:
    if not get_job(owner_key, job_id):
        return {
            "total": 0,
            "tweets": [],
            "bounds": {"date_min": None, "date_max": None},
            "threads": {},
            "handles": [],
            "handle_count": 0,
            "llm": None,
        }
    prompt = latest_llm(owner_key, job_id)
    prompt_hash = prompt["prompt_hash"] if prompt else None
    frm, where, params = _filter_sql(owner_key, job_id, filters, prompt_hash)
    order = _order(filters, bool(prompt_hash))
    cap = MAX_EXPORT_ROWS if export else MAX_RESULTS_LIMIT
    limit = max(1, min(filters.limit if not export else MAX_EXPORT_ROWS, cap))
    offset = max(0, min(filters.offset if not export else 0, 100_000))
    score = "a.score" if prompt_hash else "NULL"
    reason = "a.reason" if prompt_hash else "NULL"
    tags = "a.tags_json" if prompt_hash else "NULL"
    with connection() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS n FROM {frm} WHERE {where}", params).fetchone()["n"]
        rows = conn.execute(
            f"""
            SELECT t.tweet_id, t.created_at, t.text, t.conversation_id,
                   t.in_reply_to_screen_name, t.user_handle, t.user_name,
                   t.user_location, t.user_bio, t.reply_count, t.retweet_count,
                   t.like_count, t.quote_count, t.lang, t.has_media,
                   {score} AS llm_score, {reason} AS llm_reason, {tags} AS llm_tags
              FROM {frm}
             WHERE {where}
             ORDER BY {order}
             LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        bounds = conn.execute(
            """
            SELECT MIN(created_at) AS lo, MAX(created_at) AS hi
              FROM tweets WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        thread_rows = conn.execute(
            f"""
            SELECT t.conversation_id AS cid, COUNT(*) AS n
              FROM {frm}
             WHERE {where} AND t.conversation_id IS NOT NULL AND t.conversation_id != ''
             GROUP BY t.conversation_id
            HAVING n > 1
            """,
            params,
        ).fetchall()
        handle_rows = conn.execute(
            f"""
            SELECT t.user_handle AS handle, COUNT(*) AS n
              FROM {frm}
             WHERE {where} AND t.user_handle != ''
             GROUP BY lower(t.user_handle)
             ORDER BY n DESC, handle ASC
             LIMIT 40
            """,
            params,
        ).fetchall()
        handle_count = conn.execute(
            f"""
            SELECT COUNT(DISTINCT lower(t.user_handle)) AS n
              FROM {frm}
             WHERE {where} AND t.user_handle != ''
            """,
            params,
        ).fetchone()["n"]
    return {
        "total": int(total),
        "tweets": [_tweet_public(row) for row in rows],
        "bounds": {"date_min": bounds["lo"], "date_max": bounds["hi"]},
        "threads": {row["cid"]: int(row["n"]) for row in thread_rows},
        "handles": [{"handle": row["handle"], "count": int(row["n"])} for row in handle_rows],
        "handle_count": int(handle_count),
        "llm": prompt,
    }


def matching_handles(owner_key: str, job_id: str, filters: Filters) -> list[str]:
    if not get_job(owner_key, job_id):
        return []
    prompt = latest_llm(owner_key, job_id)
    prompt_hash = prompt["prompt_hash"] if prompt else None
    frm, where, params = _filter_sql(owner_key, job_id, filters, prompt_hash)
    with connection() as conn:
        rows = conn.execute(
            f"""
            SELECT t.user_handle AS handle
              FROM {frm}
             WHERE {where} AND t.user_handle != ''
             GROUP BY lower(t.user_handle)
             ORDER BY handle COLLATE NOCASE ASC
             LIMIT 5000
            """,
            params,
        ).fetchall()
    return [row["handle"] for row in rows]


def get_tweet(owner_key: str, job_id: str, tweet_id: str) -> dict | None:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT t.*
              FROM tweets t JOIN jobs j ON j.id = t.job_id
             WHERE t.job_id = ? AND t.tweet_id = ? AND j.owner_key = ?
            """,
            (job_id, tweet_id, owner_key),
        ).fetchone()
    if not row:
        return None
    payload = dict(row)
    raw = payload.get("raw_json")
    if isinstance(raw, str):
        try:
            payload["raw_json"] = json.loads(raw)
        except json.JSONDecodeError:
            payload["raw_json"] = None
    payload.pop("job_id", None)
    return payload


def tweets_by_ids(owner_key: str, job_id: str, tweet_ids: list[str]) -> list[dict]:
    if not tweet_ids:
        return []
    marks = ",".join("?" for _ in tweet_ids)
    with connection() as conn:
        rows = conn.execute(
            f"""
            SELECT t.tweet_id, t.created_at, t.text, t.user_handle, t.user_name,
                   t.user_location, t.user_bio
              FROM tweets t JOIN jobs j ON j.id = t.job_id
             WHERE t.job_id = ? AND j.owner_key = ? AND t.tweet_id IN ({marks})
            """,
            [job_id, owner_key, *tweet_ids],
        ).fetchall()
    order = {tweet_id: index for index, tweet_id in enumerate(tweet_ids)}
    found = [dict(row) for row in rows]
    found.sort(key=lambda item: order.get(item["tweet_id"], 10_000))
    return found


def latest_llm(owner_key: str, job_id: str) -> dict | None:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT r.prompt_hash, r.prompt, r.scorer, r.model, r.status,
                   r.total, r.done, r.error
              FROM llm_runs r JOIN jobs j ON j.id = r.job_id
             WHERE r.job_id = ? AND j.owner_key = ?
             ORDER BY r.id DESC LIMIT 1
            """,
            (job_id, owner_key),
        ).fetchone()
    return dict(row) if row else None


def llm_busy(owner_key: str) -> bool:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT 1
              FROM llm_runs r JOIN jobs j ON j.id = r.job_id
             WHERE j.owner_key = ? AND r.status = 'running'
             LIMIT 1
            """,
            (owner_key,),
        ).fetchone()
    return row is not None


def create_llm_run(owner_key: str, job_id: str, prompt_hash: str, prompt: str, model: str, total: int) -> int | None:
    if not get_job(owner_key, job_id):
        return None
    with connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO llm_runs (
                job_id, prompt_hash, prompt, model, scorer, status, total, done, error, created_at
            ) VALUES (?, ?, ?, ?, NULL, 'running', ?, 0, NULL, ?)
            """,
            (job_id, prompt_hash, prompt, model, total, now()),
        )
        return int(cur.lastrowid)


def update_llm_run(run_id: int, **fields) -> None:
    allowed = {"status", "done", "scorer", "error", "total"}
    if set(fields) - allowed:
        raise ValueError("Unknown llm field.")
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connection() as conn:
        conn.execute(
            f"UPDATE llm_runs SET {assignments} WHERE id = ?",
            [*fields.values(), run_id],
        )


def save_annotation(
    owner_key: str,
    job_id: str,
    tweet_id: str,
    prompt_hash: str,
    score: float | None,
    tags: dict,
    reason: str,
) -> None:
    if not get_job(owner_key, job_id):
        return
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO llm_annotations (
                job_id, tweet_id, prompt_hash, score, tags_json, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, tweet_id, prompt_hash) DO UPDATE SET
                score = excluded.score,
                tags_json = excluded.tags_json,
                reason = excluded.reason,
                created_at = excluded.created_at
            """,
            (
                job_id,
                tweet_id,
                prompt_hash,
                score,
                json.dumps(tags, ensure_ascii=False),
                reason[:500],
                now(),
            ),
        )


def archive_busy(owner_key: str) -> bool:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT 1
              FROM archive_runs r JOIN jobs j ON j.id = r.job_id
             WHERE j.owner_key = ? AND r.status = 'running'
             LIMIT 1
            """,
            (owner_key,),
        ).fetchone()
    return row is not None


def create_archive_run(owner_key: str, job_id: str, source: str, total: int) -> int | None:
    if not get_job(owner_key, job_id):
        return None
    with connection() as conn:
        conn.execute(
            "DELETE FROM archive_hits WHERE job_id = ? AND source = ?",
            (job_id, source),
        )
        cur = conn.execute(
            """
            INSERT INTO archive_runs (job_id, source, status, total, done, message, created_at)
            VALUES (?, ?, 'running', ?, 0, '', ?)
            """,
            (job_id, source, total, now()),
        )
        return int(cur.lastrowid)


def update_archive_run(run_id: int, **fields) -> None:
    allowed = {"status", "done", "message", "total"}
    if set(fields) - allowed:
        raise ValueError("Unknown archive field.")
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connection() as conn:
        conn.execute(
            f"UPDATE archive_runs SET {assignments} WHERE id = ?",
            [*fields.values(), run_id],
        )


def insert_archive_hit(owner_key: str, job_id: str, hit: dict) -> None:
    if not get_job(owner_key, job_id):
        return
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO archive_hits (
                job_id, handle, source, timestamp, original_url, archive_url,
                matched_keywords, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                hit.get("handle") or "",
                hit.get("source") or "",
                hit.get("timestamp") or "",
                hit.get("original_url") or "",
                hit.get("archive_url") or "",
                hit.get("matched_keywords"),
                (hit.get("snippet") or "")[:2000],
            ),
        )


def archive_status(owner_key: str, job_id: str) -> dict:
    if not get_job(owner_key, job_id):
        return {"runs": [], "hits": []}
    with connection() as conn:
        runs = conn.execute(
            """
            SELECT source, status, total, done, message, created_at
              FROM archive_runs
             WHERE job_id = ?
               AND id IN (SELECT MAX(id) FROM archive_runs WHERE job_id = ? GROUP BY source)
             ORDER BY id DESC
            """,
            (job_id, job_id),
        ).fetchall()
        hits = conn.execute(
            """
            SELECT handle, source, timestamp, original_url, archive_url,
                   matched_keywords, snippet
              FROM archive_hits
             WHERE job_id = ?
             ORDER BY id DESC
             LIMIT 300
            """,
            (job_id,),
        ).fetchall()
    return {"runs": [dict(row) for row in runs], "hits": [dict(row) for row in hits]}


def record_busy(owner_key: str) -> bool:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT 1
              FROM record_runs r JOIN jobs j ON j.id = r.job_id
             WHERE j.owner_key = ? AND r.status = 'running'
             LIMIT 1
            """,
            (owner_key,),
        ).fetchone()
    return row is not None


def create_record_run(owner_key: str, job_id: str, query_text: str, total: int) -> int | None:
    if not get_job(owner_key, job_id):
        return None
    with connection() as conn:
        conn.execute("DELETE FROM record_hits WHERE job_id = ?", (job_id,))
        cur = conn.execute(
            """
            INSERT INTO record_runs (job_id, query_text, status, total, done, message, created_at)
            VALUES (?, ?, 'running', ?, 0, '', ?)
            """,
            (job_id, query_text[:200], total, now()),
        )
        return int(cur.lastrowid)


def update_record_run(run_id: int, **fields) -> None:
    allowed = {"status", "done", "message", "total"}
    if set(fields) - allowed:
        raise ValueError("Unknown record field.")
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connection() as conn:
        conn.execute(
            f"UPDATE record_runs SET {assignments} WHERE id = ?",
            [*fields.values(), run_id],
        )


def insert_record_hit(owner_key: str, job_id: str, hit: dict) -> None:
    if not get_job(owner_key, job_id):
        return
    kind = hit.get("kind") if hit.get("kind") in {"hit", "note", "link"} else "hit"
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO record_hits (job_id, office, kind, title, detail, url)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                (hit.get("office") or "")[:120],
                kind,
                (hit.get("title") or "")[:200],
                (hit.get("detail") or "")[:500],
                (hit.get("url") or "")[:400],
            ),
        )


def record_status(owner_key: str, job_id: str) -> dict:
    if not get_job(owner_key, job_id):
        return {"run": None, "hits": []}
    with connection() as conn:
        run = conn.execute(
            """
            SELECT query_text, status, total, done, message, created_at
              FROM record_runs
             WHERE job_id = ?
             ORDER BY id DESC
             LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        hits = conn.execute(
            """
            SELECT office, kind, title, detail, url
              FROM record_hits
             WHERE job_id = ?
             ORDER BY id
             LIMIT 400
            """,
            (job_id,),
        ).fetchall()
    return {
        "run": dict(run) if run else None,
        "hits": [dict(row) for row in hits],
    }


def fts_match(q: str) -> str:
    phrases = re.findall(r'"([^"]+)"', q)
    rest = re.sub(r'"[^"]*"', " ", q)
    parts: list[str] = []
    for phrase in phrases:
        words = re.findall(r"[\w]+", phrase, flags=re.UNICODE)
        if words:
            parts.append('"' + " ".join(words[:12]) + '"')
    for token in re.findall(r"[\w]+", rest, flags=re.UNICODE):
        if len(token) < 2:
            continue
        parts.append(f'"{token}"')
    return " AND ".join(parts[:24])


def validate_regex(pattern: str) -> str | None:
    if len(pattern) > 80:
        return "That regular expression is too long."
    if pattern.count("+") + pattern.count("*") + pattern.count("{") > 6:
        return "That regular expression is too open-ended."
    if _NESTED_REPEAT.search(pattern):
        return "That regular expression is too open-ended."
    try:
        re.compile(pattern)
    except re.error:
        return "That regular expression does not compile."
    return None


def _filter_sql(owner_key: str, job_id: str, filters: Filters, prompt_hash: str | None):
    where = ["t.job_id = ?", "j.owner_key = ?"]
    where_params: list[object] = [job_id, owner_key]
    join_fts = False
    thread = bool(filters.conversation_id)
    if thread:
        where.append("t.conversation_id = ?")
        where_params.append(filters.conversation_id)
    else:
        if filters.q and filters.mode == "regex":
            where.append(
                "(t.text REGEXP ? OR t.user_handle REGEXP ? OR ifnull(t.user_bio,'') REGEXP ? OR ifnull(t.user_location,'') REGEXP ?)"
            )
            where_params.extend([filters.q, filters.q, filters.q, filters.q])
        elif filters.q:
            match = fts_match(filters.q)
            if match:
                join_fts = True
                where.append("tweets_fts MATCH ?")
                where_params.append(match)
            else:
                where.append("0")
        if filters.handles:
            marks = ",".join("?" for _ in filters.handles)
            where.append(f"lower(t.user_handle) IN ({marks})")
            where_params.extend([handle.casefold() for handle in filters.handles])
        if filters.bio_q:
            where.append("ifnull(t.user_bio,'') LIKE ? ESCAPE '\\'")
            where_params.append(_like(filters.bio_q))
        if filters.location_q:
            where.append("ifnull(t.user_location,'') LIKE ? ESCAPE '\\'")
            where_params.append(_like(filters.location_q))
        if filters.date_from:
            where.append("t.created_at >= ?")
            where_params.append(filters.date_from)
        if filters.date_to:
            where.append("t.created_at < ?")
            where_params.append(_day_after(filters.date_to))
        if filters.min_replies is not None:
            where.append("t.reply_count >= ?")
            where_params.append(filters.min_replies)
        if filters.min_likes is not None:
            where.append("t.like_count >= ?")
            where_params.append(filters.min_likes)

    # Always join the latest scores when a pass exists, so the column is visible.
    # Thread view still shows scores; the min-score filter is ignored there.
    params: list[object] = []
    frm = "tweets t JOIN jobs j ON j.id = t.job_id"
    if join_fts:
        frm += " JOIN tweets_fts ON tweets_fts.rowid = t.rowid"
    if prompt_hash:
        frm += " LEFT JOIN llm_annotations a ON a.job_id = t.job_id AND a.tweet_id = t.tweet_id AND a.prompt_hash = ?"
        params.append(prompt_hash)
        if filters.min_llm_score is not None and not thread:
            where.append("a.score >= ?")
            where_params.append(filters.min_llm_score)
    elif filters.min_llm_score is not None and not thread:
        where.append("0")
    params.extend(where_params)
    return frm, " AND ".join(where), params


def _order(filters: Filters, has_scores: bool) -> str:
    if filters.conversation_id and filters.sort in {"newest", "oldest"}:
        return "t.created_at ASC, t.tweet_id ASC"
    if filters.sort == "oldest":
        return "t.created_at ASC, t.tweet_id ASC"
    if filters.sort == "replies":
        return "t.reply_count DESC, t.created_at DESC"
    if filters.sort == "likes":
        return "t.like_count DESC, t.created_at DESC"
    if filters.sort == "llm" and has_scores:
        return "a.score DESC NULLS LAST, t.created_at DESC"
    return "t.created_at DESC, t.tweet_id DESC"


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _day_after(value: str) -> str:
    if len(value) == 10:
        try:
            return (date.fromisoformat(value) + timedelta(days=1)).isoformat()
        except ValueError:
            return value
    return value


def _job_dict(row: sqlite3.Row) -> dict:
    payload = dict(row)
    try:
        payload["config"] = json.loads(payload.pop("query_config_json") or "{}")
    except json.JSONDecodeError:
        payload["config"] = {}
    payload["sample"] = bool(payload.get("sample"))
    payload.pop("owner_key", None)
    return payload


def _tweet_public(row: sqlite3.Row) -> dict:
    item = dict(row)
    tags_raw = item.get("llm_tags")
    scorer = ""
    tags: list[str] = []
    if isinstance(tags_raw, str) and tags_raw:
        try:
            parsed = json.loads(tags_raw)
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            scorer = str(parsed.get("scorer") or "")
            raw_tags = parsed.get("tags") or []
            if isinstance(raw_tags, list):
                tags = [str(tag) for tag in raw_tags][:8]
    item["llm_scorer"] = scorer
    item["llm_tags"] = tags
    score = item.get("llm_score")
    item["llm_score"] = None if score is None else float(score)
    handle = item.get("user_handle") or ""
    tweet_id = item.get("tweet_id") or ""
    if re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle) and re.fullmatch(r"\d{1,22}", tweet_id):
        item["status_url"] = f"https://x.com/{handle}/status/{tweet_id}"
        item["wayback_url"] = (
            "https://web.archive.org/web/*/"
            f"https://twitter.com/{handle}/status/{tweet_id}"
        )
    else:
        item["status_url"] = ""
        item["wayback_url"] = ""
    return item
