import asyncio
import json

import httpx

from app import db
from app.ingest_x import run_job
from app.llm_triage import lexical_score
import gzip

from app.pivot_wayback import (
    canonical_status_url,
    find_keywords,
    html_to_text,
    parse_cdx,
    select_indexes,
    sweep_commoncrawl,
    sweep_wayback,
    warc_page_text,
    warc_request,
    vetted_https,
    wayback_snapshot,
)
from app.query_builder import parse_config


def test_archive_urls_reject_other_hosts():
    assert vetted_https("https://web.archive.org/cdx/search/cdx?q=1", {"web.archive.org"})
    assert vetted_https("http://web.archive.org/cdx", {"web.archive.org"}) is None
    assert vetted_https("https://evil.example/web.archive.org", {"web.archive.org"}) is None
    assert vetted_https("https://169.254.169.254/latest", {"web.archive.org"}) is None
    assert canonical_status_url("https://twitter.com/nasa/status/1", "nasa") == "https://twitter.com/nasa/status/1"
    assert canonical_status_url("https://evil.example/nasa", "nasa") is None
    assert canonical_status_url("https://twitter.com/nasa.evil/status/1", "nasa") is None
    assert wayback_snapshot("20190305120000", "https://twitter.com/nasa/status/1", raw=True).startswith(
        "https://web.archive.org/web/20190305120000id_/"
    )
    assert wayback_snapshot("nope", "https://twitter.com/nasa") is None


def test_keyword_scan_strips_markup():
    html = "<html><script>sandbag</script><style>.x{color:red}</style><p>The levee held.</p></html>"
    text = html_to_text(html)
    assert "sandbag" not in text
    matched, snippet = find_keywords(text, ["levee", "annex"])
    assert matched == ["levee"]
    assert "levee" in snippet


def test_common_crawl_indexes_stay_on_the_official_host():
    body = json.dumps(
        [
            {
                "id": "CC-MAIN-2019-13",
                "from": "2019-03-01",
                "to": "2019-03-20",
                "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2019-13-index",
            },
            {
                "id": "CC-MAIN-2018-01",
                "from": "2018-01-01",
                "to": "2018-01-10",
                "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2018-01-index",
            },
            {
                "id": "evil",
                "from": "2019-03-01",
                "to": "2019-03-20",
                "cdx-api": "https://evil.example/CC-MAIN-2019-13-index",
            },
        ]
    ).encode()
    assert select_indexes(body, "2019-03-05", "2019-03-18") == [
        "https://index.commoncrawl.org/CC-MAIN-2019-13-index"
    ]


def test_wayback_sweep_drops_foreign_originals(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    db.init_db()
    db.create_job("production:user:dev", "job-one", {"date_start": "2019-03-01", "date_end": "2019-03-31"}, "q", 1, status="completed")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "evil" in str(request.url) or request.url.host != "web.archive.org":
            raise AssertionError(request.url)
        if request.url.path.startswith("/web/"):
            return httpx.Response(200, text="<p>sandbags on the levee</p>")
        payload = [
            ["timestamp", "original", "statuscode", "digest"],
            ["20190305120000", "https://twitter.com/nasa/status/99", "200", "aaa"],
            ["20190305120000", "http://169.254.169.254/latest", "200", "bbb"],
        ]
        return httpx.Response(200, json=payload)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport, follow_redirects=False)
    asyncio.run(
        sweep_wayback(
            "production:user:dev",
            "job-one",
            ["nasa"],
            "2019-03-01",
            "2019-03-31",
            ["sandbag"],
            True,
            client=client,
            pause=0,
        )
    )
    status = db.archive_status("production:user:dev", "job-one")
    originals = {hit["original_url"] for hit in status["hits"]}
    assert originals == {"https://twitter.com/nasa/status/99"}
    assert all(hit["archive_url"].startswith("https://web.archive.org/") for hit in status["hits"])
    assert any("sandbag" in (hit["matched_keywords"] or "") for hit in status["hits"])
    assert all("web.archive.org" in url for url in calls)


def test_redirect_off_archive_is_not_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    db.init_db()
    db.create_job("production:user:dev", "job-one", {}, "q", 1, status="completed")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    asyncio.run(
        sweep_wayback(
            "production:user:dev",
            "job-one",
            ["nasa"],
            "2019-03-01",
            "2019-03-02",
            [],
            False,
            client=client,
            pause=0,
        )
    )
    assert seen
    assert set(seen) == {"web.archive.org"}
    assert db.archive_status("production:user:dev", "job-one")["hits"] == []


def test_chunked_job_pauses_and_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    db.init_db()
    config = parse_config(
        {
            "keywords_all": "river",
            "date_start": "2019-03-01",
            "date_end": "2019-03-03",
            "chunk_size": "daily",
            "exclude_retweets": False,
        }
    )
    from app.query_builder import build

    built = build(config)
    db.create_job("production:user:dev", "jobloop1", config, built.query, len(built.chunks), status="running")

    seen = {"n": 0}

    async def collector(query: str):
        assert "since:" not in query
        assert "until:" not in query
        seen["n"] += 1
        return [
            {
                "tweet_id": str(100 + seen["n"]),
                "created_at": "2019-03-02T00:00:00+00:00",
                "text": f"river {query}",
                "conversation_id": "1",
                "user_handle": "sablegauge",
                "user_name": "Gauge",
                "user_location": "Graywick",
                "user_bio": "watcher",
                "reply_count": 0,
                "like_count": 1,
            }
        ]

    asyncio.run(run_job("jobloop1", "production:user:dev", collector=collector))
    job = db.get_job("production:user:dev", "jobloop1")
    assert job["status"] == "completed"
    assert job["chunks_done"] == 3
    assert job["tweets_captured"] == 3


def test_stop_ends_the_remaining_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    db.init_db()
    config = parse_config(
        {
            "keywords_all": "river",
            "date_start": "2019-03-01",
            "date_end": "2019-03-04",
            "chunk_size": "daily",
            "exclude_retweets": False,
        }
    )
    from app.query_builder import build

    built = build(config)
    db.create_job("production:user:dev", "jobstop1", config, built.query, len(built.chunks))

    async def collector(query: str):
        db.update_job("production:user:dev", "jobstop1", status="completed", current_label="Stopped")
        return []

    asyncio.run(run_job("jobstop1", "production:user:dev", collector=collector))
    job = db.get_job("production:user:dev", "jobstop1")
    assert job["chunks_done"] == 1
    assert job["status"] == "completed"
    assert job["current_label"] == "Stopped"


def test_lexical_score_is_labeled_and_ranks_the_flood():
    flood = lexical_score(
        "Score how relevant this is to sandbag crews on the levee",
        {"text": "Bring a shovel for the sandbag line at the levee.", "user_bio": "", "user_location": "", "user_handle": "tom"},
    )
    bread = lexical_score(
        "Score how relevant this is to sandbag crews on the levee",
        {"text": "Sourdough at noon if the flour arrives.", "user_bio": "bakery", "user_location": "", "user_handle": "bakery"},
    )
    assert flood["score"] > bread["score"]
    assert flood["scorer"] == "lexical"
    assert "Ollama was not used" in flood["reason"]


def test_cdx_parser_ignores_a_bare_error():
    assert parse_cdx(b"Blocked") == []


def _warc(html: str) -> bytes:
    http = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n" + html.encode()
    record = (
        b"WARC/1.0\r\nWARC-Type: response\r\n\r\n" + http
    )
    return gzip.compress(record)


def test_common_crawl_downloads_the_stored_page(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    db.init_db()
    db.create_job("production:user:dev", "job-cc", {}, "q", 1, status="completed")
    filename = "crawl-data/CC-MAIN-2019-13/segments/1552912345.67/warc/CC-MAIN-20190315120000-20190315140000-00012.warc.gz"
    assert warc_request(filename, "100", "40")[0].startswith("https://data.commoncrawl.org/")
    assert warc_request("../etc/passwd", "0", "10") is None
    assert warc_request(filename, "0", "90000000") is None
    blob = _warc("<html><p>The levee crew stacked sandbags.</p></html>")
    assert "sandbags" in warc_page_text(blob)
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "index.commoncrawl.org" and request.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[{
                    "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2019-13-index",
                    "from": "2019-03-01",
                    "to": "2019-03-31",
                }],
            )
        if request.url.host == "index.commoncrawl.org":
            return httpx.Response(
                200,
                text=json.dumps({
                    "timestamp": "20190315120000",
                    "url": "https://twitter.com/nasa/status/99",
                    "status": "200",
                    "filename": filename,
                    "offset": "100",
                    "length": "40",
                }),
            )
        if request.url.host != "data.commoncrawl.org":
            raise AssertionError(request.url)
        assert request.headers["range"] == "bytes=100-139"
        return httpx.Response(206, content=blob)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    asyncio.run(
        sweep_commoncrawl(
            "production:user:dev",
            "job-cc",
            ["nasa"],
            "2019-03-01",
            "2019-03-31",
            client=client,
            pause=0,
        )
    )
    status = db.archive_status("production:user:dev", "job-cc")
    assert status["runs"][0]["message"] == "Downloaded 1 stored page."
    assert "sandbags" in status["hits"][0]["snippet"]
    assert set(hosts) <= {"index.commoncrawl.org", "data.commoncrawl.org"}
