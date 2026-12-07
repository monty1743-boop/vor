from app.ingest_x import backoff_seconds, parse_search_page, scrub


def _post(tweet_id="123", text="Sandbags at the annex", note=None, media=False):
    tweet = {
        "id": tweet_id,
        "text": text,
        "created_at": "2019-03-05T15:02:00.000Z",
        "author_id": "55",
        "conversation_id": "9001001",
        "in_reply_to_user_id": "77",
        "lang": "en",
        "public_metrics": {
            "reply_count": 8,
            "retweet_count": 1,
            "like_count": 64,
            "quote_count": 0,
        },
    }
    if note:
        tweet["note_tweet"] = {"text": note}
    if media:
        tweet["attachments"] = {"media_keys": ["3_1"]}
    return tweet


def test_parser_reads_users_notes_and_the_next_page():
    payload = {
        "data": [_post(note="The long note about the levee.", media=True), _post("456", "Second")],
        "includes": {
            "users": [
                {
                    "id": "55",
                    "name": "Helen Pell",
                    "username": "councilor_pell",
                    "description": "Graywick village council.",
                    "location": "Graywick, IL",
                },
                {"id": "77", "username": "sablegauge", "name": "Gauge"},
            ],
            "media": [{"media_key": "3_1", "type": "photo"}],
        },
        "meta": {"result_count": 2, "next_token": "CURSOR1"},
    }
    tweets, cursor = parse_search_page(payload)
    assert cursor == "CURSOR1"
    assert [tweet["tweet_id"] for tweet in tweets] == ["123", "456"]
    assert tweets[0]["text"] == "The long note about the levee."
    assert tweets[0]["user_handle"] == "councilor_pell"
    assert tweets[0]["user_name"] == "Helen Pell"
    assert tweets[0]["user_bio"].startswith("Graywick")
    assert tweets[0]["in_reply_to_screen_name"] == "sablegauge"
    assert tweets[0]["has_media"] is True
    assert tweets[0]["like_count"] == 64
    assert tweets[0]["created_at"].startswith("2019-03-05T15:02:00")


def test_parser_skips_user_objects_and_tombstones():
    payload = {
        "data": [
            {"id": "not-a-number", "text": "skip"},
            {"username": "not_a_tweet", "description": "bio"},
        ],
        "meta": {},
    }
    tweets, cursor = parse_search_page(payload)
    assert tweets == []
    assert cursor is None


def test_backoff_and_scrub(monkeypatch):
    assert backoff_seconds(1) == 30
    assert backoff_seconds(2) == 60
    assert backoff_seconds(5) == 120
    assert "auth_token=***" in scrub("failed auth_token=secret&ct0=other")
    assert "secret" not in scrub("failed auth_token=secret")
    token = "b" * 40
    monkeypatch.setenv("STRATA_X_BEARER", token)
    assert token not in scrub(f"failed {token}")
