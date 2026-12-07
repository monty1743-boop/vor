"""Public archive pivots for handles already in a result set.

Requests go only to web.archive.org, index.commoncrawl.org, and
data.commoncrawl.org, and only to URLs this module builds. Redirects that
leave those hosts are dropped. A Common Crawl hit is fetched as the one WARC
record named by the index, not by visiting the original site.
"""

from __future__ import annotations

import gzip
import json
import logging
import re
from datetime import date
from html import unescape
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx

from app import db
from app.settings import MAX_CC_INDEXES, MAX_CC_PAGES, MAX_CDX_ROWS, MAX_HTML_BYTES, MAX_HTML_SCANS

logger = logging.getLogger("vor.pivot")

_ARCHIVE_HOSTS = {"web.archive.org", "index.commoncrawl.org", "data.commoncrawl.org"}
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STAMP = re.compile(r"^\d{8,14}$")
_WARC_FILE = re.compile(
    r"^crawl-data/CC-MAIN-\d{4}-\d{2}/segments/[0-9.]+/warc/CC-MAIN-\d{14}-\d{14}-\d+\.warc\.gz$"
)
_UA = "VorHistoricalSearch/1.0 (personal historical research)"


class UnsafeURL(Exception):
    pass


def vetted_https(url: str, hosts: set[str]) -> str | None:
    if not isinstance(url, str):
        return None
    if any(char in url for char in ("\n", "\r", "\\", " ")):
        return None
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or parts.username or parts.password:
        return None
    if parts.port not in (None, 443):
        return None
    host = (parts.hostname or "").lower()
    if host not in hosts:
        return None
    return urlunsplit((parts.scheme, host, parts.path or "/", parts.query, ""))


def canonical_status_url(url: str, handle: str) -> str | None:
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if any(char in raw for char in ("\n", "\r", "\\")):
        return None
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or parts.username or parts.password:
        return None
    if parts.port not in (None, 80, 443):
        return None
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host == "mobile.twitter.com":
        host = "twitter.com"
    if host not in {"twitter.com", "x.com"}:
        return None
    path = parts.path or "/"
    prefix = "/" + handle.casefold()
    lowered = path.casefold()
    if lowered != prefix and not lowered.startswith(prefix + "/"):
        return None
    return urlunsplit(("https", host, path, parts.query, ""))


def wayback_snapshot(timestamp: str, original: str, *, raw: bool = False) -> str | None:
    if not _STAMP.fullmatch(timestamp or ""):
        return None
    if not original.startswith("https://"):
        return None
    mark = f"{timestamp}id_" if raw else timestamp
    url = f"https://web.archive.org/web/{mark}/{original}"
    return vetted_https(url, {"web.archive.org"})


def parse_keywords(value: str) -> list[str]:
    if not isinstance(value, str):
        return []
    bits = value.split(",") if "," in value else value.split()
    found: list[str] = []
    for bit in bits:
        word = " ".join(bit.split())
        if 2 <= len(word) <= 40:
            found.append(word)
        if len(found) >= 8:
            break
    return found


def html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<script\b[^>]*>.*?</script>", " ", html)
    text = re.sub(r"(?is)<style\b[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def find_keywords(text: str, keywords: list[str]) -> tuple[list[str], str]:
    lowered = text.casefold()
    matched: list[str] = []
    first_at: int | None = None
    for keyword in keywords:
        at = lowered.find(keyword.casefold())
        if at < 0:
            continue
        matched.append(keyword)
        if first_at is None or at < first_at:
            first_at = at
    if first_at is None:
        return [], ""
    start = max(0, first_at - 70)
    snippet = text[start : start + 180].strip()
    snippet = re.sub(r"[\x00-\x1f]+", " ", snippet)
    return matched, snippet[:180]


def parse_cdx(body: bytes) -> list[dict]:
    if len(body) > 2_000_000:
        return []
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        return []
    header = [str(cell) for cell in data[0]]
    index = {name: pos for pos, name in enumerate(header)}
    rows: list[dict] = []
    for item in data[1:]:
        if not isinstance(item, list):
            continue

        def cell(name: str, item=item) -> str:
            pos = index.get(name)
            if pos is None or pos >= len(item) or item[pos] is None:
                return ""
            return str(item[pos])

        rows.append(
            {
                "timestamp": cell("timestamp"),
                "original": cell("original"),
                "statuscode": cell("statuscode"),
            }
        )
    return rows


def parse_commoncrawl(body: bytes) -> list[dict]:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return []
    items: list = []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = []
        if isinstance(parsed, list):
            items = parsed
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    rows: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "timestamp": str(item.get("timestamp") or ""),
                "url": str(item.get("url") or ""),
                "status": str(item.get("status") or ""),
                "filename": str(item.get("filename") or ""),
                "offset": str(item.get("offset") or ""),
                "length": str(item.get("length") or ""),
            }
        )
    return rows



def warc_request(filename: str, offset: str, length: str) -> tuple[str, str] | None:
    """One compressed record on data.commoncrawl.org, or nothing if the location is not theirs."""
    if not _WARC_FILE.fullmatch(filename or ""):
        return None
    try:
        start = int(offset)
        size = int(length)
    except (TypeError, ValueError):
        return None
    if start < 0 or not 1 <= size <= 2_000_000:
        return None
    url = vetted_https(f"https://data.commoncrawl.org/{filename}", {"data.commoncrawl.org"})
    if not url:
        return None
    return url, f"bytes={start}-{start + size - 1}"


def warc_page_text(blob: bytes) -> str:
    """Plain text from one gzipped WARC response record."""
    if not blob:
        return ""
    try:
        raw = gzip.decompress(blob)
    except OSError:
        return ""
    if not raw.startswith(b"WARC/"):
        return ""
    parts = raw.split(b"\r\n\r\n", 2)
    if len(parts) < 3:
        parts = raw.split(b"\n\n", 2)
    if len(parts) < 3:
        return ""
    body = parts[2][:MAX_HTML_BYTES]
    return html_to_text(body.decode("utf-8", "replace"))


def select_indexes(body: bytes, date_start: str, date_end: str) -> list[str]:
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    start = _parse_day(date_start)
    end = _parse_day(date_end)
    chosen: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        api = item.get("cdx-api")
        if not isinstance(api, str) or not api.startswith("https://index.commoncrawl.org/CC-MAIN-"):
            continue
        if ".." in api or vetted_https(api, {"index.commoncrawl.org"}) is None:
            continue
        frm = _parse_day(str(item.get("from") or ""))
        to = _parse_day(str(item.get("to") or ""))
        if start and end and frm and to and (to < start or frm > end):
            continue
        chosen.append(api.split("?", 1)[0])
        if len(chosen) >= MAX_CC_INDEXES:
            break
    return chosen


async def sweep_wayback(
    owner_key: str,
    job_id: str,
    handles: list[str],
    date_start: str,
    date_end: str,
    keywords: list[str],
    scan_html: bool,
    *,
    client: httpx.AsyncClient | None = None,
    pause: float = 0.35,
) -> None:
    run_id = db.create_archive_run(owner_key, job_id, "wayback", len(handles))
    if run_id is None:
        return
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(20.0), follow_redirects=False, headers={"User-Agent": _UA})
    scans_left = MAX_HTML_SCANS if scan_html and keywords else 0
    try:
        for index, handle in enumerate(handles):
            if not db.get_job(owner_key, job_id):
                db.update_archive_run(run_id, status="error", message="The search was deleted.")
                return
            for pattern in (f"twitter.com/{handle}/status/*", f"twitter.com/{handle}"):
                rows = parse_cdx(await _fetch(client, _cdx_url(pattern, date_start, date_end)))
                for row in rows:
                    original = canonical_status_url(row["original"], handle)
                    if not original or not _STAMP.fullmatch(row["timestamp"]):
                        continue
                    archive = wayback_snapshot(row["timestamp"], original)
                    if not archive:
                        continue
                    matched: str | None = None
                    snippet = ""
                    if scans_left > 0 and "/status/" in original:
                        raw_url = wayback_snapshot(row["timestamp"], original, raw=True)
                        scans_left -= 1
                        if raw_url:
                            html = (await _fetch(client, raw_url, limit=MAX_HTML_BYTES)).decode("utf-8", "replace")
                            found, snippet = find_keywords(html_to_text(html), keywords)
                            matched = ", ".join(found)
                        else:
                            matched = ""
                    db.insert_archive_hit(
                        owner_key,
                        job_id,
                        {
                            "handle": handle,
                            "source": "wayback",
                            "timestamp": row["timestamp"],
                            "original_url": original,
                            "archive_url": archive,
                            "matched_keywords": matched,
                            "snippet": snippet,
                        },
                    )
            db.update_archive_run(run_id, done=index + 1)
            if pause:
                import asyncio

                await asyncio.sleep(pause)
        db.update_archive_run(run_id, status="completed", done=len(handles), message="")
    except Exception:
        logger.exception("wayback sweep failed")
        db.update_archive_run(run_id, status="error", message="The Wayback sweep stopped early.")
    finally:
        if own_client:
            await client.aclose()


async def sweep_commoncrawl(
    owner_key: str,
    job_id: str,
    handles: list[str],
    date_start: str,
    date_end: str,
    *,
    client: httpx.AsyncClient | None = None,
    pause: float = 0.35,
) -> None:
    run_id = db.create_archive_run(owner_key, job_id, "commoncrawl", len(handles))
    if run_id is None:
        return
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(20.0), follow_redirects=False, headers={"User-Agent": _UA})
    try:
        catalog = await _fetch(client, "https://index.commoncrawl.org/collinfo.json")
        indexes = select_indexes(catalog, date_start, date_end)
        if not indexes:
            db.update_archive_run(
                run_id,
                status="completed",
                done=len(handles),
                message="No Common Crawl index overlapped those dates.",
            )
            return
        downloaded = 0
        for index, handle in enumerate(handles):
            if not db.get_job(owner_key, job_id):
                db.update_archive_run(run_id, status="error", message="The search was deleted.")
                return
            pages_left = MAX_CC_PAGES
            for api in indexes:
                query = urlencode(
                    {
                        "url": f"twitter.com/{handle}/status/",
                        "matchType": "prefix",
                        "output": "json",
                        "fl": "timestamp,url,status,filename,offset,length",
                        "filter": "status:200",
                        "limit": "15",
                    }
                )
                target = vetted_https(f"{api}?{query}", {"index.commoncrawl.org"})
                if not target:
                    continue
                for row in parse_commoncrawl(await _fetch(client, target)):
                    if row["status"] and row["status"] not in {"200", "200.0"}:
                        continue
                    if not _in_range(row["timestamp"], date_start, date_end):
                        continue
                    original = canonical_status_url(row["url"], handle)
                    if not original:
                        continue
                    stamp = row["timestamp"] if _STAMP.fullmatch(row["timestamp"]) else ""
                    archive = f"https://web.archive.org/web/*/{original}"
                    if vetted_https(archive, {"web.archive.org"}) is None:
                        archive = ""
                    page = ""
                    located = warc_request(row["filename"], row["offset"], row["length"])
                    if located and pages_left > 0:
                        record_url, byte_range = located
                        page = warc_page_text(
                            await _fetch(
                                client,
                                record_url,
                                headers={"Range": byte_range},
                                accept=(200, 206),
                            )
                        )
                        if page:
                            pages_left -= 1
                            downloaded += 1
                    snippet = page[:1600]
                    db.insert_archive_hit(
                        owner_key,
                        job_id,
                        {
                            "handle": handle,
                            "source": "commoncrawl",
                            "timestamp": stamp,
                            "original_url": original,
                            "archive_url": archive,
                            "matched_keywords": None,
                            "snippet": snippet,
                        },
                    )
            db.update_archive_run(run_id, done=index + 1)
            if pause:
                import asyncio

                await asyncio.sleep(pause)
        db.update_archive_run(
            run_id,
            status="completed",
            done=len(handles),
            message=(
                f"Downloaded {downloaded} stored page{'s' if downloaded != 1 else ''}."
                if downloaded
                else "Index hits only. No crawl file location was returned."
            ),
        )
    except Exception:
        logger.exception("common crawl sweep failed")
        db.update_archive_run(run_id, status="error", message="The Common Crawl lookup stopped early.")
    finally:
        if own_client:
            await client.aclose()


def _cdx_url(pattern: str, date_start: str, date_end: str) -> str:
    params = {
        "url": pattern,
        "output": "json",
        "fl": "timestamp,original,statuscode,digest",
        "filter": "statuscode:200",
        "collapse": "digest",
        "limit": str(MAX_CDX_ROWS),
    }
    start = _ymd(date_start)
    end = _ymd(date_end)
    if start:
        params["from"] = start
    if end:
        params["to"] = end
    return "https://web.archive.org/cdx/search/cdx?" + urlencode(params)


async def _fetch(
    client: httpx.AsyncClient,
    url: str,
    *,
    limit: int = 2_000_000,
    depth: int = 0,
    headers: dict[str, str] | None = None,
    accept: tuple[int, ...] = (200,),
) -> bytes:
    vetted = vetted_https(url, _ARCHIVE_HOSTS)
    if not vetted:
        return b""
    status = 0
    location = ""
    async with client.stream("GET", vetted, headers=headers) as response:
        status = response.status_code
        if status in {301, 302, 303, 307, 308}:
            location = response.headers.get("location") or ""
        elif status not in accept:
            return b""
        else:
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                room = limit - total
                if room <= 0:
                    break
                piece = chunk[:room]
                chunks.append(piece)
                total += len(piece)
                if total >= limit:
                    break
            return b"".join(chunks)
    if status not in {301, 302, 303, 307, 308} or depth >= 1:
        return b""
    nxt = urljoin(vetted, location)
    if vetted_https(nxt, _ARCHIVE_HOSTS) is None:
        return b""
    return await _fetch(client, nxt, limit=limit, depth=depth + 1, headers=headers, accept=accept)


def _parse_day(value: str) -> date | None:
    if not _DATE.fullmatch(value or ""):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _ymd(value: str) -> str:
    parsed = _parse_day(value)
    return parsed.strftime("%Y%m%d") if parsed else ""


def _in_range(timestamp: str, date_start: str, date_end: str) -> bool:
    digits = re.sub(r"\D", "", timestamp or "")[:8]
    if len(digits) < 8:
        return True
    start = _ymd(date_start)
    end = _ymd(date_end)
    if start and digits < start:
        return False
    if end and digits > end:
        return False
    return True
