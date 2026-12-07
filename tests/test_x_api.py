import asyncio

import pytest

from app import db
from app.ingest_x import XAuthError, XPlanError, search_query
from app.query_builder import build, parse_config


def _form(**overrides):
    base = {
        "keywords_all": "river",
        "date_start": "2019-03-01",
        "date_end": "2019-03-01",
        "chunk_size": "daily",
        "exclude_retweets": False,
    }
    base.update(overrides)
    return base


def test_wide_radius_is_left_out_and_web_operators_are_translated():
    wide = build(parse_config(_form(latitude="41.8", longitude="-87.6", radius="30", radius_unit="mi")))
    assert "point_radius" not in wide.query
    assert any("25" in warning for warning in wide.warnings)

    raw = build(
        parse_config(
            {
                "use_raw": True,
                "raw_query": "levee filter:media -filter:nativeretweets geocode:41.8781,-87.6298,10mi",
                "date_start": "2019-03-01",
                "date_end": "2019-03-01",
                "chunk_size": "daily",
            }
        )
    )
    assert "has:media" in raw.query
    assert "filter:" not in raw.query
    assert "-is:retweet" in raw.query
    assert "point_radius:[-87.6298 41.8781 10mi]" in raw.query


def _page(tweet_id: str, text: str, next_token: str | None):
    payload = {
        "data": [
            {
                "id": tweet_id,
                "text": text,
                "created_at": "2019-03-01T00:00:00.000Z",
                "author_id": "9",
                "conversation_id": tweet_id,
                "lang": "en",
                "public_metrics": {"like_count": 1, "reply_count": 0, "retweet_count": 0, "quote_count": 0},
            }
        ],
        "includes": {"users": [{"id": "9", "username": "sablegauge", "name": "Gauge"}]},
        "meta": {"result_count": 1},
    }
    if next_token:
        payload["meta"]["next_token"] = next_token
    return payload


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None, headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self):
        return self._payload


def test_search_pages_the_archive_and_hides_the_token(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    token = "b" * 40
    monkeypatch.setenv("X_BEARER", token)
    monkeypatch.setattr("app.ingest_x.MIN_INTERVAL", 0)
    db.init_db()
    db.create_job("production:user:dev", "jobapi1", {}, "river", 1, status="running")
    calls = []

    class Client:
        def __init__(self, *args, **kwargs):
            assert kwargs.get("follow_redirects") is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None, headers=None):
            calls.append((url, dict(params or {}), dict(headers or {})))
            if len(calls) == 1:
                return _Response(200, _page("101", "first", "NEXT"))
            return _Response(200, _page("102", "second", None))

    monkeypatch.setattr("app.ingest_x.httpx.AsyncClient", Client)
    tweets = asyncio.run(
        search_query(
            "river until:2020-10-06 filter:media",
            "production:user:dev",
            "jobapi1",
            start="2020-09-07",
            end="2020-10-07",
        )
    )
    assert [tweet["tweet_id"] for tweet in tweets] == ["101", "102"]
    assert calls[0][0] == "https://api.x.com/2/tweets/search/all"
    assert calls[0][1]["query"] == "river has:media"
    assert "until:" not in calls[0][1]["query"]
    assert calls[0][1]["start_time"] == "2020-09-07T00:00:00Z"
    assert calls[0][1]["end_time"] == "2020-10-07T00:00:00Z"
    assert "next_token" not in calls[0][1]
    assert calls[1][1]["next_token"] == "NEXT"
    assert calls[0][2]["Authorization"] == f"Bearer {token}"
    assert token not in str(tweets)


def test_redirects_and_rejected_tokens_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("X_BEARER", "c" * 40)
    monkeypatch.setattr("app.ingest_x.MIN_INTERVAL", 0)
    db.init_db()
    db.create_job("production:user:dev", "jobapi2", {}, "river", 1, status="running")

    class Client:
        def __init__(self, status_code):
            self.status_code = status_code

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None, headers=None):
            assert "evil.example" not in url
            return _Response(self.status_code, headers={"location": "https://evil.example/steal"})

    monkeypatch.setattr("app.ingest_x.httpx.AsyncClient", lambda *args, **kwargs: Client(302))
    with pytest.raises(RuntimeError, match="redirected"):
        asyncio.run(search_query("river", "production:user:dev", "jobapi2"))

    monkeypatch.setattr("app.ingest_x.httpx.AsyncClient", lambda *args, **kwargs: Client(401))
    with pytest.raises(XAuthError, match="X_BEARER"):
        asyncio.run(search_query("river", "production:user:dev", "jobapi2"))

    monkeypatch.setattr("app.ingest_x.httpx.AsyncClient", lambda *args, **kwargs: Client(403))
    with pytest.raises(XPlanError, match="full-archive"):
        asyncio.run(search_query("river", "production:user:dev", "jobapi2"))
