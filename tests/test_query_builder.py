from datetime import date, timedelta

import pytest

from app.query_builder import build, external_dorks, parse_config
from app.settings import ollama_host


def _form(**overrides):
    base = {
        "keywords_all": "Sable flood",
        "keywords_any": "sandbag, levee",
        "exact_phrase": "flood stage",
        "exclude": "giveaway",
        "date_start": "2019-03-01",
        "date_end": "2019-03-20",
        "chunk_size": "weekly",
        "from_handles": "@councilor_pell, mara_lin",
        "to_handles": "",
        "mention_handles": "graywick_em",
        "exclude_retweets": True,
        "replies_only": False,
        "has_media": True,
        "include_links": False,
        "latitude": "",
        "longitude": "",
        "radius": "",
        "radius_unit": "mi",
    }
    base.update(overrides)
    return base


def test_structured_query_quotes_operators_and_groups_handles():
    built = build(parse_config(_form(keywords_all="Sable from:root")))
    assert '"from:root"' in built.query
    assert "(from:councilor_pell OR from:mara_lin)" in built.query
    assert "@graywick_em" in built.query
    assert '"flood stage"' in built.query
    assert "-giveaway" in built.query
    assert "-is:retweet" in built.query
    assert "has:media" in built.query
    assert "since:" not in built.query
    assert "until:" not in built.query
    assert built.chunks[0].since == "2019-03-01"
    assert not built.errors


def test_weekly_windows_cover_each_day_once():
    built = build(parse_config(_form()))
    seen = set()
    for chunk in built.chunks:
        cursor = date.fromisoformat(chunk.since)
        until = date.fromisoformat(chunk.until)
        assert "since:" not in chunk.query
        assert "until:" not in chunk.query
        while cursor < until:
            assert cursor not in seen
            seen.add(cursor)
            cursor += timedelta(days=1)
    assert min(seen) == date(2019, 3, 1)
    assert max(seen) == date(2019, 3, 20)


def test_monthly_chunks_honor_leap_day():
    built = build(
        parse_config(
            _form(
                keywords_all="river",
                keywords_any="",
                exact_phrase="",
                from_handles="",
                mention_handles="",
                date_start="2020-01-31",
                date_end="2020-03-15",
                chunk_size="monthly",
                has_media=False,
                exclude_retweets=False,
            )
        )
    )
    assert [(chunk.since, chunk.until) for chunk in built.chunks] == [
        ("2020-01-31", "2020-02-29"),
        ("2020-02-29", "2020-03-16"),
    ]


def test_too_many_daily_windows_is_an_error():
    built = build(
        parse_config(
            _form(
                date_start="2010-01-01",
                date_end="2012-01-01",
                chunk_size="daily",
                keywords_any="",
                exact_phrase="",
                from_handles="",
                mention_handles="",
            )
        )
    )
    assert built.errors
    assert built.chunks == []


def test_bad_handle_is_skipped_and_geocode_is_formatted():
    built = build(
        parse_config(
            _form(
                from_handles="ok_name, has-hyphen",
                latitude="41.8781",
                longitude="-87.6298",
                radius="10",
                radius_unit="mi",
            )
        )
    )
    assert any("Skipped" in warning for warning in built.warnings)
    assert "point_radius:[-87.6298 41.8781 10mi]" in built.query


def test_partial_geocode_and_reversed_dates():
    partial = build(parse_config(_form(latitude="10")))
    assert any("together" in warning for warning in partial.warnings)
    reversed_dates = build(parse_config(_form(date_start="2019-04-02", date_end="2019-04-01")))
    assert any("before the start" in error for error in reversed_dates.errors)


def test_raw_query_dates_are_replaced_per_window():
    built = build(
        parse_config(
            {
                "use_raw": True,
                "raw_query": 'levee since:1999-01-01 until:1999-02-01 from:kept',
                "date_start": "2019-03-01",
                "date_end": "2019-03-03",
                "chunk_size": "daily",
            }
        )
    )
    assert "1999" not in built.query
    assert "since:" not in built.chunks[0].query
    assert "until:" not in built.chunks[0].query
    assert built.chunks[0].since == "2019-03-01"
    assert built.chunks[0].until == "2019-03-02"
    assert "from:kept" in built.chunks[0].query


def test_dorks_stay_on_the_search_engines():
    result = external_dorks(
        ["graywick_em", "bad/handle", "nasa"],
        ["flood stage", "levee"],
        "2019-03-05",
        "2019-03-18",
        total_handles=3,
    )
    assert result["handles"] == ["graywick_em", "nasa"]
    assert result["links"]
    for link in result["links"]:
        assert link["url"].startswith("https://")
        assert any(
            link["url"].startswith(prefix)
            for prefix in (
                "https://www.google.com/search?",
                "https://www.bing.com/search?",
                "https://yandex.com/search/?",
            )
        )
        assert "site:twitter.com/" in link["url"] or "site%3Atwitter.com" in link["url"]


def test_ollama_host_cannot_leave_loopback(monkeypatch):
    monkeypatch.setattr("app.settings.in_docker", lambda: False)
    monkeypatch.setenv("OLLAMA_HOST", "http://169.254.169.254/latest")
    assert ollama_host() == "http://127.0.0.1:11434"
    monkeypatch.setenv("OLLAMA_HOST", "http://host.docker.internal:11434")
    assert ollama_host() == "http://127.0.0.1:11434"
    monkeypatch.setattr("app.settings.in_docker", lambda: True)
    monkeypatch.setenv("OLLAMA_HOST", "http://host.docker.internal:11434")
    assert ollama_host() == "http://host.docker.internal:11434"
    monkeypatch.setenv("OLLAMA_HOST", "http://169.254.169.254/latest")
    assert ollama_host() == "http://127.0.0.1:11434"


def test_non_object_config_is_rejected():
    with pytest.raises(ValueError):
        parse_config(["nope"])


def test_other_sources_run_without_an_x_query():
    built = build(
        parse_config(
            {
                "search_x": False,
                "search_wayback": True,
                "search_commoncrawl": True,
                "archive_handles": "nasa",
                "date_start": "2020-09-07",
                "date_end": "2020-10-06",
                "record_last": "River",
                "record_first": "Ada",
            }
        )
    )
    assert built.errors == []
    assert built.chunks == []


def test_archive_without_handles_is_an_error():
    built = build(
        parse_config(
            {
                "search_x": False,
                "search_wayback": True,
                "date_start": "2020-09-07",
                "date_end": "2020-10-06",
            }
        )
    )
    assert any("handles" in error for error in built.errors)
