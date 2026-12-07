import asyncio

import httpx
import pytest

from app import db
from app.records import (
    PROPERTY_ORIGINS,
    RecordQuery,
    choose_snapshots,
    parse_booking_rows,
    parse_court_rows,
    parse_discord_members,
    parse_grave_rows,
    parse_slack_users,
    parse_telegram_chat,
    parse_idoc_rows,
    parse_officer_rows,
    parse_youtube_rows,
    parse_population_xls,
    parse_property_rows,
    parse_query,
    parse_roster_rows,
    parse_warrant_rows,
    planned_offices,
    public_directory_links,
    population_snapshots,
    sweep_records,
    vetted_record_url,
)
from datetime import date
import io
import xlwt


def test_query_rejects_a_blank_or_odd_name():
    assert isinstance(parse_query({"last": " "}), str)
    assert isinstance(parse_query({"last": "R"}), str)
    assert isinstance(parse_query({"last": "River", "house": "12A"}), str)
    parsed = parse_query({"last": "O'Brien", "first": "Ada", "house": "10", "street": "Main"})
    assert parsed.label() == "O'Brien, Ada · 10 Main"


def test_mclean_is_part_of_the_sweep():
    names = " ".join(planned_offices(RecordQuery("River", "Ada")))
    assert "McLean County property" in names
    assert "McLean County criminal cases" in names
    assert "McLean County civil cases" in names
    assert any(origin.endswith("mcleanil.devnetwedge.com") for _name, origin in PROPERTY_ORIGINS)


def test_record_urls_stay_on_the_office_host():
    hosts = {"propertytax.peoriacounty.gov"}
    assert vetted_record_url("https://propertytax.peoriacounty.gov/Search/", hosts)
    assert vetted_record_url("https://evil.example/propertytax.peoriacounty.gov", hosts) is None
    assert vetted_record_url("https://propertytax.peoriacounty.gov.evil.example/", hosts) is None
    assert vetted_record_url("http://inmates.bluhorse.com/default.aspx?ID=WCCF", {"inmates.bluhorse.com"})
    assert vetted_record_url("https://inmates.bluhorse.com/", {"inmates.bluhorse.com"}) is None


def test_property_parser_keeps_the_owner_pin_and_address():
    body = b"""{"data":[{"full_names":"RIVER, ADA","property_key_masked":"01-02-003","address":"10 MAIN ST","year":2024,"property_type":"Parcel"}]}"""
    rows = parse_property_rows(body, RecordQuery("River", "Ada"))
    assert rows == [{"title": "RIVER, ADA", "detail": "01-02-003, 10 MAIN ST, 2024, Parcel"}]
    assert parse_property_rows(body, RecordQuery("River", "Quinn")) == []


def test_court_parser_reads_the_grid_and_the_empty_page():
    html = """
    <table id="gvSearchResults"><tr><th></th><th>Name</th><th>Year Of Birth</th></tr>
    <tr><td><a>2024CM1</a></td><td>RIVER, ADA</td><td>1981</td></tr></table>
    """
    assert parse_court_rows(html)[0]["title"] == "RIVER, ADA"
    assert parse_court_rows("No Records Found. Please double check.") == []


def test_idoc_parser_keeps_the_surname_and_number():
    html = "R00001  |  01-02-1980  |  RIVER, ADA        X00002  |  03-04-1970  |  RIVERS, QUINN"
    rows = parse_idoc_rows(html, RecordQuery("River"))
    assert rows == [{"title": "RIVER, ADA", "detail": "IDOC R00001, born 01-02-1980"}]
    assert parse_idoc_rows("Inmate NOT found", RecordQuery("River")) == []


def test_warrant_parser_does_not_treat_a_longer_name_as_a_match():
    html = """
    <span class="customDetail">Name: </span>BLACKSMITH, ADA
    <span class="customDetail">Name: </span>RIVER, ADA
    <span class="customDetail">Date of Birth: </span>01/02/1980
    """
    rows = parse_warrant_rows(html, RecordQuery("River"))
    assert len(rows) == 1
    assert rows[0]["title"] == "RIVER, ADA"
    assert "01/02/1980" in rows[0]["detail"]


def test_roster_parser_matches_a_table_row_and_a_comma_name():
    table = "<table><tr><td>01-02-2026</td><td>RIVER</td><td>ADA</td><td>LOCAL</td></tr></table>"
    assert "RIVER" in parse_roster_rows(table, RecordQuery("River", "Ada"))[0]["title"]
    plain = "<div>RIVER, ADA</div><div>OTHER, QUINN</div>"
    assert parse_roster_rows(plain, RecordQuery("River"))[0]["title"] == "RIVER, ADA"


def test_population_file_follows_the_search_dates():
    html = """
    <a href="/content/dam/sept-2020-prison-pop.xls">Prison Population on 09-30-20 Data Set</a>
    <a href="/content/dam/dec-2020-prison-stock.xls">Prison Population on 12-31-20 Data Set</a>
    <a href="https://evil.example/march.xls">Prison Population on 03-31-20 Data Set</a>
    """
    snaps = population_snapshots(html)
    assert [item[0].isoformat() for item in snaps] == ["2020-09-30", "2020-12-31"]
    chosen = choose_snapshots(snaps, date(2020, 9, 7), date(2020, 10, 6))
    assert chosen == [(date(2020, 9, 30), "https://idoc.illinois.gov/content/dam/sept-2020-prison-pop.xls")]


def test_population_sheet_keeps_the_named_person():
    book = xlwt.Workbook()
    sheet = book.add_sheet("Prison Pop")
    sheet.write(5, 1, "IDOC #")
    sheet.write(5, 2, "Name")
    sheet.write(6, 1, "R00001")
    sheet.write(6, 2, "RIVER, ADA")
    sheet.write(7, 1, "R00002")
    sheet.write(7, 2, "OTHER, QUINN")
    buffer = io.BytesIO()
    book.save(buffer)
    rows = parse_population_xls(buffer.getvalue(), RecordQuery("River", "Ada"), date(2020, 9, 30))
    assert rows == [{"title": "RIVER, ADA", "detail": "IDOC R00001, population on 2020-09-30"}]


def test_booking_rows_use_the_search_dates():
    html = """
    <table><tr><td>09-15-2020</td><td>10:00</td><td>1</td><td>RIVER</td><td>ADA</td><td></td><td></td><td></td><td></td><td>THEFT</td></tr>
    <tr><td>01-02-2019</td><td>10:00</td><td>2</td><td>RIVER</td><td>ADA</td><td></td><td></td><td></td><td></td><td>OLD</td></tr></table>
    """
    rows = parse_booking_rows(html, RecordQuery("River", "Ada"), date(2020, 9, 7), date(2020, 10, 6))
    assert len(rows) == 1
    assert "09-15-2020" in rows[0]["detail"]


def test_sweep_links_the_captcha_offices_and_reads_the_exports(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    db.init_db()
    db.create_job(
        "production:user:dev",
        "job-one",
        {"date_start": "2020-09-07", "date_end": "2020-10-06"},
        "q",
        1,
        status="completed",
    )
    book = xlwt.Workbook()
    sheet = book.add_sheet("Prison Pop")
    sheet.write(5, 1, "IDOC #")
    sheet.write(5, 2, "Name")
    sheet.write(6, 1, "R00001")
    sheet.write(6, 2, "RIVER, ADA")
    buffer = io.BytesIO()
    book.save(buffer)
    xls = buffer.getvalue()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "idoc.illinois.gov" and request.url.path.endswith(".html"):
            body = '<a href="/content/dam/sept-2020-prison-pop.xls">Prison Population on 09-30-20 Data Set</a>'
            return httpx.Response(200, text=body)
        if request.url.host == "idoc.illinois.gov":
            return httpx.Response(200, content=xls)
        if request.url.host == "sheriff.tazewell-il.gov":
            html = "<table><tr><td>09-15-2020</td><td></td><td>1</td><td>RIVER</td><td>ADA</td><td></td><td></td><td></td><td></td><td>THEFT</td></tr></table>"
            return httpx.Response(200, text=html)
        if request.url.host == "beta.ptb.illinois.gov":
            html = "<table><tr><td>Details</td><td>65090801</td><td>Ada</td><td></td><td>River</td></tr></table>"
            return httpx.Response(200, text=html)
        if request.url.host == "www.gravelocator.cem.va.gov":
            return httpx.Response(200, text="<b>No Results were found for your search.</b>")
        if request.url.host == "www.youtube.com":
            body = '"videoRenderer":{"videoId":"abcdefghijk","title":{"runs":[{"text":"Ada River talk"}]}}'
            return httpx.Response(200, text=body)
        raise AssertionError(request.url)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    asyncio.run(
        sweep_records(
            "production:user:dev",
            "job-one",
            RecordQuery("River", "Ada"),
            date_start="2020-09-07",
            date_end="2020-10-06",
            client=client,
            pause=0,
        )
    )
    status = db.record_status("production:user:dev", "job-one")
    assert status["run"]["status"] == "completed"
    kinds = {(hit["office"], hit["kind"]) for hit in status["hits"]}
    assert ("Peoria County property", "link") in kinds
    assert ("McLean County criminal cases", "link") in kinds
    assert any(hit["office"] == "Illinois prisons" and hit["kind"] == "hit" and hit["title"] == "RIVER, ADA" for hit in status["hits"])
    assert any(hit["office"] == "Tazewell County custody" and "09-15-2020" in hit["detail"] for hit in status["hits"])
    assert "propertytax.peoriacounty.gov" not in seen
    assert "publicaccess.mcleancountyil.gov" not in seen


def test_public_directories_are_links_for_the_person():
    links = public_directory_links(RecordQuery("River", "Ada"))
    offices = {item["office"] for item in links}
    assert {
        "Instagram",
        "Facebook",
        "LinkedIn",
        "TikTok",
        "YouTube",
        "Illinois nurse and professional licenses",
        "National nurse license check",
    } <= offices
    instagram = next(item for item in links if item["office"] == "Instagram")
    assert instagram["url"].startswith("https://www.instagram.com/")
    assert "Ada+River" in instagram["url"] or "Ada%20River" in instagram["url"]
    assert all(item["kind"] == "link" for item in links)
    assert all(item["url"].startswith("https://") for item in links)
    assert "INSTAGRAM_ACCESS_TOKEN" in instagram["detail"]


def test_officer_grave_and_youtube_parsers():
    officers = parse_officer_rows(
        "<table><tr><td>Details</td><td>65090801</td><td>Ada</td><td>Q</td><td>River</td></tr></table>",
        RecordQuery("River", "Ada"),
    )
    assert officers[0]["detail"] == "PTB 65090801"
    assert parse_grave_rows("<b>No Results were found for your search.</b>", RecordQuery("River")) == []
    grave = (
        'Name:</div></th><td class="x"><div class="p-2">RIVER, ADA</div></td>'
        'Date of Death:</div></th><td class="x"><div class="p-2">02/09/1934</div></td>'
    )
    assert parse_grave_rows(grave, RecordQuery("River", "Ada"))[0]["title"] == "RIVER, ADA"
    videos = parse_youtube_rows(
        '"videoRenderer":{"videoId":"abcdefghijk","title":{"runs":[{"text":"Ada River talk"}]}}'
    )
    assert videos[0]["url"].endswith("abcdefghijk")


def test_chat_parsers_keep_a_matching_name():
    discord_rows = parse_discord_members(
        [{"user": {"id": "9", "username": "ada", "global_name": "Ada River"}, "nick": ""}],
        RecordQuery("River", "Ada"),
    )
    assert discord_rows[0]["url"] == "https://discord.com/users/9"
    assert parse_telegram_chat({"ok": True, "result": {"username": "ada", "first_name": "Ada", "last_name": "River"}})["url"] == "https://t.me/ada"
    assert parse_telegram_chat({"ok": False}) is None
    slack_rows = parse_slack_users(
        {"ok": True, "members": [{"name": "ada", "profile": {"real_name": "Ada River", "display_name": "ada"}}]},
        RecordQuery("River", "Ada"),
    )
    assert slack_rows[0]["title"] == "Ada River"
