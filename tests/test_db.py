from app import db
from app.demo_data import sample_tweets


def _ready(tmp_path, monkeypatch, name="t.db"):
    monkeypatch.setenv("STRATA_DB", str(tmp_path / name))
    db.init_db()


def _seed(owner="production:user:dev"):
    db.create_job(owner, "job-one", {"keywords_all": "Sable"}, "Sable", 1, status="completed")
    db.insert_tweets(owner, "job-one", sample_tweets())
    return owner


def test_fts_finds_sandbags_and_ignores_other_owners(tmp_path, monkeypatch):
    _ready(tmp_path, monkeypatch)
    owner = _seed()
    db.create_job("other", "job-two", {}, "Sable", 1, status="completed")
    db.insert_tweets("other", "job-two", sample_tweets()[:1])

    found = db.query_tweets(owner, "job-one", db.Filters(q="sandbag"))
    assert found["total"] >= 3
    assert all("sandbag" in tweet["text"].lower() for tweet in found["tweets"])
    assert db.get_job(owner, "job-two") is None
    assert db.query_tweets(owner, "job-two", db.Filters(q="sandbag"))["total"] == 0
    assert db.query_tweets("other", "job-two", db.Filters())["total"] == 1


def test_date_filter_is_inclusive_of_the_end_day(tmp_path, monkeypatch):
    _ready(tmp_path, monkeypatch)
    owner = _seed()
    day = db.query_tweets(owner, "job-one", db.Filters(date_from="2019-03-05", date_to="2019-03-05"))
    assert day["total"] == 4
    later = db.query_tweets(owner, "job-one", db.Filters(date_to="2019-03-04"))
    assert later["total"] == 0


def test_thread_view_returns_every_captured_reply(tmp_path, monkeypatch):
    _ready(tmp_path, monkeypatch)
    owner = _seed()
    threaded = db.query_tweets(
        owner,
        "job-one",
        db.Filters(conversation_id="9001001", q="sourdough", sort="newest"),
    )
    assert threaded["total"] == 4
    assert [tweet["tweet_id"] for tweet in threaded["tweets"]] == [
        "9001001",
        "9001002",
        "9001003",
        "9001004",
    ]


def test_regex_bio_location_and_likes(tmp_path, monkeypatch):
    _ready(tmp_path, monkeypatch)
    owner = _seed()
    gauges = db.query_tweets(owner, "job-one", db.Filters(q=r"\d+\.\d+ ft", mode="regex"))
    assert gauges["total"] >= 3
    springfield = db.query_tweets(owner, "job-one", db.Filters(location_q="Springfield"))
    assert [tweet["user_handle"] for tweet in springfield["tweets"]] == ["prairie_desk"]
    loved = db.query_tweets(owner, "job-one", db.Filters(min_likes=50, sort="likes"))
    assert loved["tweets"][0]["like_count"] >= loved["tweets"][-1]["like_count"]
    assert all(tweet["like_count"] >= 50 for tweet in loved["tweets"])


def test_delete_removes_the_full_text_index(tmp_path, monkeypatch):
    _ready(tmp_path, monkeypatch)
    owner = _seed()
    assert db.delete_job(owner, "job-one")
    assert db.query_tweets(owner, "job-one", db.Filters(q="sandbag"))["total"] == 0
    with db.connection() as conn:
        left = conn.execute("SELECT COUNT(*) AS n FROM tweets_fts").fetchone()["n"]
    assert left == 0


def test_open_ended_regex_is_rejected():
    assert db.validate_regex(r"(a+)+")
    assert db.validate_regex(r"sandbags?") is None
