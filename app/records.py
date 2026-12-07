"""County and state public-record searches for one name.

Each request is built in this module. Redirects that leave the office's host
are dropped. Human checks, captchas, and paid portals are not bypassed.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx

from app import db
from app.settings import MAX_RECORD_BYTES, MAX_RECORD_HITS

logger = logging.getLogger("vor.records")

_UA = "VorHistoricalSearch/1.0 (personal local research)"
_LAST = re.compile(r"^[A-Za-z][A-Za-z' .-]{1,39}$")
_FIRST = re.compile(r"^[A-Za-z][A-Za-z' .-]{0,39}$")
_STREET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .'/-]{0,39}$")
_HOUSE = re.compile(r"^\d{1,8}$")
_IDOC_ROW = re.compile(
    r"([A-Z]\d{5})\s*\|\s*(\d{2}-\d{2}-\d{4})\s*\|\s*"
    r"([A-Z][A-Z'-]{1,40},\s*[A-Z][A-Z.' -]{0,30}?)(?=\s{2,}|\s+[A-Z]\d{5}|\s*$)"
)
_HTTP_ONLY = {"inmates.bluhorse.com"}

PROPERTY_ORIGINS = (
    ("Peoria County property", "https://propertytax.peoriacounty.gov"),
    ("Tazewell County property", "https://tazewellil.devnetwedge.com"),
    ("Woodford County property", "https://woodfordil.devnetwedge.com"),
    ("McLean County property", "https://mcleanil.devnetwedge.com"),
)

COURT_PAGES = (
    (
        "McLean County criminal cases",
        "https://publicaccess.mcleancountyil.gov/PubAC_SearchCriminal.aspx",
    ),
    (
        "McLean County civil cases",
        "https://publicaccess.mcleancountyil.gov/PubAC_SearchCivil.aspx",
    ),
)

ROSTERS = (
    ("Tazewell County custody", "https://sheriff.tazewell-il.gov/inmate-lookup-c/"),
    ("Tazewell County warrants", "https://sheriff.tazewell-il.gov/inmate-lookup-w/"),
    ("Woodford County jail", "http://inmates.bluhorse.com/default.aspx?ID=WCCF"),
)

NOT_QUERIED = (
    (
        "Peoria County circuit court",
        "https://portal-ilpeoria.tylertech.cloud/Portal/Home/Dashboard/29",
        "The court portal asks for a human check before the search form. Vor does not bypass that check.",
    ),
    (
        "Tazewell County circuit court",
        "https://portal-iltazewell.tylertech.cloud/Portal/Home/Dashboard/29",
        "The court portal asks for a human check before the search form. Vor does not bypass that check.",
    ),
    (
        "Woodford County circuit court",
        "https://www.woodford-county.org/373/Criminal-Division",
        "The clerk's online case search is a private site that also sells a paid tier.",
    ),
    (
        "Illinois business entities",
        "https://apps.ilsos.gov/businessentitysearch/",
        "The Secretary of State form did not answer a plain request, so it is left for a person to open.",
    ),
    (
        "Illinois offender registry",
        "https://sor.isp.illinois.gov/sorpublic/",
        "The registry is a script page behind an agreement screen. Vor does not bypass that screen.",
    ),
    (
        "Illinois professional licenses",
        "https://online-dfpr.micropact.com/lookup/licenselookup.aspx",
        "The license lookup uses a captcha. Vor does not bypass it.",
    ),
    (
        "McLean County jail",
        "https://www.mcleancountyil.gov/95/Sheriff",
        "The sheriff publishes the custody list in a mobile app, not on a web search.",
    ),
)


@dataclass(frozen=True)
class RecordQuery:
    last: str
    first: str = ""
    house: str = ""
    street: str = ""

    def label(self) -> str:
        who = self.last if not self.first else f"{self.last}, {self.first}"
        where = " ".join(part for part in (self.house, self.street) if part)
        return who if not where else f"{who} · {where}"


def parse_query(payload: dict) -> RecordQuery | str:
    if not isinstance(payload, dict):
        return "The records body has to be an object."

    def field(name: str) -> str:
        value = payload.get(name, "")
        if value is None:
            return ""
        if not isinstance(value, str):
            return "\x00"
        return " ".join(value.split())

    last = field("last")
    first = field("first")
    house = field("house")
    street = field("street")
    if "\x00" in (last, first, house, street):
        return "Names and the street have to be text."
    if not _LAST.fullmatch(last):
        return "Enter a last name using letters, spaces, hyphens, or apostrophes."
    if first and not _FIRST.fullmatch(first):
        return "The first name can use letters, spaces, hyphens, or apostrophes."
    if house and not _HOUSE.fullmatch(house):
        return "The house number has to be digits."
    if street and not _STREET.fullmatch(street):
        return "The street can use letters, numbers, and spaces."
    return RecordQuery(last=last, first=first, house=house, street=street)


def planned_offices(query: RecordQuery) -> list[str]:
    names = [office for office, _origin in PROPERTY_ORIGINS]
    names.extend(office for office, _url in COURT_PAGES)
    names.append("Peoria County warrants")
    names.append("Illinois prisons")
    names.extend(office for office, _url in ROSTERS)
    if not query.first:
        names = [name if "McLean County c" not in name else f"{name} (needs a first name)" for name in names]
    return names


def vetted_record_url(url: str, hosts: set[str]) -> str | None:
    if not isinstance(url, str) or any(char in url for char in ("\n", "\r", "\\", " ")):
        return None
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if host not in hosts or parts.username or parts.password:
        return None
    if host in _HTTP_ONLY:
        if parts.scheme != "http" or parts.port not in (None, 80):
            return None
    elif parts.scheme != "https" or parts.port not in (None, 443):
        return None
    return urlunsplit((parts.scheme, host, parts.path or "/", parts.query, ""))


def parse_property_rows(body: bytes, query: RecordQuery) -> list[dict]:
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return []
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    hits: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        owner = _plain(row.get("full_names") or row.get("full_name") or "")
        if query.first and query.first.casefold() not in owner.casefold():
            continue
        pin = _plain(row.get("property_key_masked") or row.get("property_key") or "")
        address = _plain(row.get("address") or "")
        year = _plain(row.get("year") or "")
        kind = _plain(row.get("property_type") or "Parcel")
        hits.append(
            {
                "title": owner or pin or "Parcel",
                "detail": ", ".join(part for part in (pin, address, year, kind) if part),
            }
        )
        if len(hits) >= MAX_RECORD_HITS:
            break
    return hits


def parse_court_rows(html: str) -> list[dict]:
    if "No Records Found" in html:
        return []
    grid = re.search(r'id="gvSearchResults"[\s\S]*?</table>', html, re.I)
    if not grid:
        return []
    hits: list[dict] = []
    for row in re.findall(r"<tr\b[^>]*>([\s\S]*?)</tr>", grid.group(0), re.I)[1:]:
        cells = [_plain(cell) for cell in re.findall(r"<td\b[^>]*>([\s\S]*?)</td>", row, re.I)]
        cells = [cell for cell in cells if cell]
        if len(cells) < 2:
            continue
        hits.append({"title": cells[1], "detail": " · ".join(cells)})
        if len(hits) >= MAX_RECORD_HITS:
            break
    return hits


def parse_idoc_rows(html: str, query: RecordQuery) -> list[dict]:
    if "Inmate NOT found" in html:
        return []
    hits: list[dict] = []
    for number, born, name in _IDOC_ROW.findall(html):
        surname = name.split(",")[0].strip()
        if surname.casefold() != query.last.casefold():
            continue
        if query.first and query.first.casefold() not in name.casefold():
            continue
        hits.append({"title": _plain(name), "detail": f"IDOC {number}, born {born}"})
        if len(hits) >= MAX_RECORD_HITS:
            break
    return hits


def parse_warrant_rows(html: str, query: RecordQuery) -> list[dict]:
    hits: list[dict] = []
    blocks = re.split(r'(?i)<span class="customDetail">\s*Name:\s*</span>', html)[1:]
    for block in blocks:
        name = _plain(block.split("<", 1)[0])
        surname = name.split(",")[0].strip()
        if surname.casefold() != query.last.casefold():
            continue
        if query.first and query.first.casefold() not in name.casefold():
            continue
        pairs = re.findall(
            r'(?i)<span class="customDetail">\s*([^<:]+):\s*</span>\s*([^<]*)',
            block,
        )
        extra = []
        for label, value in pairs:
            label = _plain(label)
            value = _plain(value)
            if value and label.casefold() in {"date of birth", "city / state / zip", "charge", "warrant"}:
                extra.append(f"{label}: {value}")
        hits.append({"title": name, "detail": "; ".join(extra)})
        if len(hits) >= MAX_RECORD_HITS:
            break
    return hits


def parse_roster_rows(html: str, query: RecordQuery) -> list[dict]:
    hits: list[dict] = []
    seen: set[str] = set()

    def add(text: str) -> None:
        cleaned = _plain(text)
        if len(cleaned) < 3 or cleaned.casefold() in seen or not _name_in(cleaned, query):
            return
        seen.add(cleaned.casefold())
        hits.append({"title": cleaned[:180], "detail": cleaned[:500]})

    for row in re.findall(r"<tr\b[^>]*>([\s\S]*?)</tr>", html, re.I):
        cells = [_plain(cell) for cell in re.findall(r"<td\b[^>]*>([\s\S]*?)</td>", row, re.I)]
        if cells:
            add(" | ".join(cell for cell in cells if cell))
        if len(hits) >= MAX_RECORD_HITS:
            return hits
    if hits:
        return hits
    plain = _plain(html)
    for match in re.finditer(
        r"\b[A-Za-z][A-Za-z'-]{1,40},\s+[A-Za-z][A-Za-z'-]{1,20}(?:\s+[A-Z])?(?!\w)",
        plain,
    ):
        add(match.group(0))
        if len(hits) >= MAX_RECORD_HITS:
            break
    return hits


async def sweep_records(
    owner_key: str,
    job_id: str,
    query: RecordQuery,
    *,
    client: httpx.AsyncClient | None = None,
    pause: float = 0.35,
) -> None:
    offices = _live_offices()
    run_id = db.create_record_run(owner_key, job_id, query.label(), len(offices) + len(NOT_QUERIED))
    if run_id is None:
        return
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(20.0), follow_redirects=False, headers={"User-Agent": _UA})
    found = 0
    try:
        for index, (office, url, kind) in enumerate(offices):
            if not db.get_job(owner_key, job_id):
                db.update_record_run(run_id, status="error", message="The search was deleted.")
                return
            try:
                rows = await _search_one(client, kind, url, query)
            except Exception:
                logger.exception("record source failed")
                rows = None
            if rows is None:
                _note(owner_key, job_id, office, url, "That office did not answer.")
            elif not rows and kind == "court" and not query.first:
                _note(owner_key, job_id, office, url, "McLean case search needs a first name or initial.")
            else:
                found += len(rows)
                link = f"{url}/Search/" if kind == "property" else url
                if kind == "warrants":
                    link = "https://www.peoriacounty.gov/FormCenter/CustomView/48"
                for row in rows:
                    db.insert_record_hit(
                        owner_key,
                        job_id,
                        {
                            "office": office,
                            "kind": "hit",
                            "title": row["title"],
                            "detail": row["detail"],
                            "url": link,
                        },
                    )
            db.update_record_run(run_id, done=index + 1)
            if pause:
                import asyncio

                await asyncio.sleep(pause)
        for office, url, reason in NOT_QUERIED:
            _note(owner_key, job_id, office, url, reason)
        db.update_record_run(
            run_id,
            status="completed",
            done=len(offices) + len(NOT_QUERIED),
            message=f"{found} matching rows. A human check or a paid portal was not bypassed.",
        )
    except Exception:
        logger.exception("record sweep failed")
        db.update_record_run(run_id, status="error", message="The records sweep stopped early.")
    finally:
        if own_client:
            await client.aclose()


def _live_offices() -> list[tuple[str, str, str]]:
    offices = [(name, origin, "property") for name, origin in PROPERTY_ORIGINS]
    offices.extend((name, url, "court") for name, url in COURT_PAGES)
    offices.append(
        (
            "Peoria County warrants",
            "https://www.peoriacounty.gov/Admin/FormCenter/Home/CustomViewPartial/48",
            "warrants",
        )
    )
    offices.append(
        (
            "Illinois prisons",
            "https://www.idoc.state.il.us/subsections/search/ISListInmates2.asp",
            "idoc",
        )
    )
    offices.extend((name, url, "roster") for name, url in ROSTERS)
    return offices


def _note(owner_key: str, job_id: str, office: str, url: str, detail: str) -> None:
    db.insert_record_hit(
        owner_key,
        job_id,
        {"office": office, "kind": "note", "title": office, "detail": detail, "url": url},
    )


async def _search_one(client: httpx.AsyncClient, kind: str, url: str, query: RecordQuery) -> list[dict] | None:
    if kind == "property":
        return await _property(client, url, query)
    if kind == "court":
        if not query.first:
            return []
        return await _court(client, url, query)
    if kind == "warrants":
        return await _warrants(client, url, query)
    if kind == "idoc":
        return await _idoc(client, url, query)
    if kind == "roster":
        return await _roster(client, url, query)
    return None


async def _property(client: httpx.AsyncClient, origin: str, query: RecordQuery) -> list[dict] | None:
    host = urlsplit(origin).hostname or ""
    hosts = {host}
    opened = await _exchange(client, "GET", f"{origin}/Search/", hosts)
    if opened is None or opened.status_code != 200:
        return None
    form = {
        "search_tab": "parcel-search",
        "property_key": "",
        "owner_name": query.last,
        "house_number": query.house,
        "house_number_min": query.house,
        "house_number_max": query.house,
        "street_name": query.street,
        "community_name": "",
    }
    posted = await _exchange(
        client,
        "POST",
        f"{origin}/Search/ExecuteParcelSearch",
        hosts,
        data=form,
        headers={"Referer": f"{origin}/Search/", "Content-Type": "application/x-www-form-urlencoded"},
    )
    if posted is None:
        return None
    results = await _exchange(
        client,
        "POST",
        f"{origin}/Search/Results",
        hosts,
        data={"draw": "1", "start": "0", "length": str(MAX_RECORD_HITS)},
        headers={"Referer": f"{origin}/Search/SearchResults", "X-Requested-With": "XMLHttpRequest"},
    )
    if results is None or results.status_code != 200:
        return None
    return parse_property_rows(results.content, query)


async def _court(client: httpx.AsyncClient, url: str, query: RecordQuery) -> list[dict] | None:
    hosts = {urlsplit(url).hostname or ""}
    opened = await _exchange(client, "GET", url, hosts)
    if opened is None or opened.status_code != 200:
        return None
    html = opened.text
    button = _input_value(html, "btnSearch")
    if not button:
        return None
    form = _hidden_fields(html)
    form.update(
        {
            "rbSearch": "Name",
            "txtLastName": query.last,
            "txtFirstName": query.first,
            "btnSearch": button,
        }
    )
    posted = await _exchange(
        client,
        "POST",
        url,
        hosts,
        data=form,
        headers={"Referer": url, "Content-Type": "application/x-www-form-urlencoded"},
    )
    if posted is None or posted.status_code != 200:
        return None
    return parse_court_rows(posted.text)


async def _warrants(client: httpx.AsyncClient, url: str, query: RecordQuery) -> list[dict] | None:
    hosts = {urlsplit(url).hostname or ""}
    target = f"{url}?{urlencode({'pageSize': '10', 'page': '1', 'keyword': query.last})}"
    opened = await _exchange(client, "GET", target, hosts)
    if opened is None or opened.status_code != 200:
        return None
    return parse_warrant_rows(opened.text, query)


async def _idoc(client: httpx.AsyncClient, url: str, query: RecordQuery) -> list[dict] | None:
    hosts = {urlsplit(url).hostname or ""}
    posted = await _exchange(
        client,
        "POST",
        url,
        hosts,
        data={"selectlist1": "Last", "type": "Last", "idoc": query.last, "submit": "Find"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if posted is None or posted.status_code != 200:
        return None
    return parse_idoc_rows(posted.text, query)


async def _roster(client: httpx.AsyncClient, url: str, query: RecordQuery) -> list[dict] | None:
    hosts = {urlsplit(url).hostname or ""}
    opened = await _exchange(client, "GET", url, hosts)
    if opened is None or opened.status_code != 200:
        return None
    return parse_roster_rows(opened.text, query)


async def _exchange(client: httpx.AsyncClient, method: str, url: str, hosts: set[str], **kwargs) -> httpx.Response | None:
    current = vetted_record_url(url, hosts)
    if not current:
        return None
    for _ in range(3):
        response = await client.request(method, current, **kwargs)
        if len(response.content) > MAX_RECORD_BYTES:
            return None
        if response.status_code not in {301, 302, 303, 307, 308}:
            return response
        nxt = urljoin(current, response.headers.get("location") or "")
        current = vetted_record_url(nxt, hosts)
        if not current:
            return None
        method = "GET"
        kwargs.pop("data", None)
    return None


def _hidden_fields(html: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for tag in re.findall(r"<input\b[^>]*>", html, re.I):
        if not re.search(r'type="hidden"', tag, re.I):
            continue
        name = re.search(r'name="([^"]+)"', tag)
        if not name:
            continue
        value = re.search(r'value="([^"]*)"', tag)
        found[name.group(1)] = value.group(1) if value else ""
    return found


def _input_value(html: str, name: str) -> str:
    for tag in re.findall(r"<input\b[^>]*>", html, re.I):
        if re.search(rf'name="{re.escape(name)}"', tag):
            value = re.search(r'value="([^"]*)"', tag)
            if value and value.group(1):
                return value.group(1)
    return ""


def _plain(value: object) -> str:
    text = re.sub(r"(?i)<br\s*/?>", ", ", str(value or ""))
    text = re.sub(r"(?is)<script\b[^>]*>.*?</script>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _name_in(text: str, query: RecordQuery) -> bool:
    if not re.search(rf"\b{re.escape(query.last)}\b", text, re.I):
        return False
    if query.first and not re.search(rf"\b{re.escape(query.first)}\b", text, re.I):
        return False
    return True
