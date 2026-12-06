from app.ingest_playwright import backoff_seconds, parse_search_timeline, scrub


def _tweet(rest_id="123", text="Sandbags at the annex", screen="councilor_pell", note=None, wrapper=False):
    tweet = {
        "__typename": "Tweet",
        "rest_id": rest_id,
        "core": {
            "user_results": {
                "result": {
                    "__typename": "User",
                    "rest_id": "55",
                    "core": {"screen_name": screen, "name": "Helen Pell"},
                    "legacy": {
                        "description": "Graywick village council.",
                        "location": "Graywick, IL",
                    },
                }
            }
        },
        "legacy": {
            "full_text": text,
            "created_at": "Tue Mar 05 15:02:00 +0000 2019",
            "conversation_id_str": "9001001",
            "in_reply_to_screen_name": None,
            "reply_count": 8,
            "retweet_count": 1,
            "favorite_count": 64,
            "quote_count": 0,
            "lang": "en",
            "entities": {},
        },
    }
    if note:
        tweet["note_tweet"] = {"note_tweet_results": {"result": {"text": note}}}
    if wrapper:
        return {"__typename": "TweetWithVisibilityResults", "tweet": tweet}
    return tweet


def test_parser_reads_wrapped_tweets_notes_and_cursors():
    payload = {
        "data": {
            "search_by_raw_query": {
                "search_timeline": {
                    "timeline": {
                        "instructions": [
                            {
                                "type": "TimelineAddEntries",
                                "entries": [
                                    {
                                        "entryId": "tweet-123",
                                        "content": {
                                            "itemContent": {
                                                "tweet_results": {"result": _tweet(wrapper=True, note="The long note about the levee.")}
                                            }
                                        },
                                    },
                                    {
                                        "entryId": "tweet-456",
                                        "content": {"itemContent": {"tweet_results": {"result": _tweet("456", "Second")}}},
                                    },
                                    {
                                        "entryId": "cursor-bottom",
                                        "content": {"cursorType": "Bottom", "value": "CURSOR1"},
                                    },
                                ],
                            }
                        ]
                    }
                }
            }
        }
    }
    tweets, cursor = parse_search_timeline(payload)
    assert cursor == "CURSOR1"
    assert [tweet["tweet_id"] for tweet in tweets] == ["123", "456"]
    assert tweets[0]["text"] == "The long note about the levee."
    assert tweets[0]["user_handle"] == "councilor_pell"
    assert tweets[0]["user_name"] == "Helen Pell"
    assert tweets[0]["user_bio"].startswith("Graywick")
    assert tweets[0]["like_count"] == 64
    assert tweets[0]["created_at"].startswith("2019-03-05T15:02:00")


def test_parser_skips_user_objects_and_tombstones():
    payload = {
        "legacy": {"screen_name": "not_a_tweet", "description": "bio"},
        "rest_id": "9",
        "tombstone": {"__typename": "TweetTombstone", "rest_id": "8"},
    }
    tweets, cursor = parse_search_timeline(payload)
    assert tweets == []
    assert cursor is None


def test_backoff_and_scrub():
    assert backoff_seconds(1) == 30
    assert backoff_seconds(2) == 60
    assert backoff_seconds(5) == 120
    assert "auth_token=***" in scrub("failed auth_token=secret&ct0=other")
    assert "secret" not in scrub("failed auth_token=secret")
