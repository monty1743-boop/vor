import asyncio

import httpx
import pytest

from app import db
from app.records import (
    PROPERTY_ORIGINS,
    RecordQuery,
    parse_court_rows,
    parse_idoc_rows,
    parse_property_rows,
    parse_query,
    parse_roster_rows,
    parse_warrant_rows,
    planned_offices,
    sweep_records,
    vetted_record_url,
)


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


def test_sweep_drops_a_redirect_off_the_county_host(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DB", str(tmp_path / "t.db"))
    db.init_db()
    db.create_job("production:user:dev", "job-one", {}, "q", 1, status="completed")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host != "propertytax.peoriacounty.gov":
            return httpx.Response(200, text="foreign")
        if request.url.path == "/Search/":
            return httpx.Response(200, text="ok", headers={"set-cookie": "ASP.NET_SessionId=abc; Path=/"})
        if request.url.path.endswith("ExecuteParcelSearch"):
            return httpx.Response(302, headers={"location": "https://evil.example/steal"})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    asyncio.run(sweep_records("production:user:dev", "job-one", RecordQuery("River"), client=client, pause=0))
    status = db.record_status("production:user:dev", "job-one")
    assert status["run"]["status"] == "completed"
    assert "evil.example" not in seen
    peoria = [hit for hit in status["hits"] if hit["office"] == "Peoria County property"]
    assert peoria and all(hit["kind"] == "note" for hit in peoria)


def test_sweep_stores_a_property_hit_and_a_mclean_case(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DB", str(tmp_path / "t.db"))
    db.init_db()
    db.create_job("production:user:dev", "job-one", {}, "q", 1, status="completed")

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "mcleanil.devnetwedge.com" and request.url.path == "/Search/Results":
            body = {
                "data": [
                    {
                        "full_names": "RIVER, ADA",
                        "property_key_masked": "12-34-567",
                        "address": "10 MAIN",
                        "year": 2024,
                        "property_type": "Parcel",
                    }
                ]
            }
            return httpx.Response(200, json=body)
        if host == "mcleanil.devnetwedge.com" and request.url.path.endswith("ExecuteParcelSearch"):
            return httpx.Response(302, headers={"location": "/Search/SearchResults"})
        if host == "mcleanil.devnetwedge.com":
            return httpx.Response(200, text="search")
        if host == "publicaccess.mcleancountyil.gov" and request.method == "GET":
            return httpx.Response(
                200,
                text='<input type="hidden" name="__VIEWSTATE" value="abc"><input name="btnSearch" value="Search">',
            )
        if host == "publicaccess.mcleancountyil.gov":
            return httpx.Response(
                200,
                text='<table id="gvSearchResults"><tr><th></th><th>Name</th></tr><tr><td>2024CM1</td><td>RIVER, ADA</td><td>1981</td></tr></table>',
            )
        if host == "www.idoc.state.il.us":
            return httpx.Response(200, text="Inmate NOT found")
        if host == "www.peoriacounty.gov":
            return httpx.Response(200, text="<div>no names</div>")
        return httpx.Response(200, text="<table></table>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    asyncio.run(sweep_records("production:user:dev", "job-one", RecordQuery("River", "Ada"), client=client, pause=0))
    status = db.record_status("production:user:dev", "job-one")
    titles = {hit["title"] for hit in status["hits"] if hit["kind"] == "hit"}
    assert "RIVER, ADA" in titles
    assert any(hit["office"] == "McLean County criminal cases" and hit["kind"] == "hit" for hit in status["hits"])
    assert any(hit["office"] == "McLean County civil cases" and hit["kind"] == "hit" for hit in status["hits"])
    assert status["run"]["status"] == "completed"
