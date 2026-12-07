"""County and state public records for one name and a date window.

Prison population files and the published jail roster are downloaded.
Every other office is a link the person opens and completes themselves.
Redirects that leave an allowed host are dropped.
"""

from __future__ import annotations

import json
import os
import logging
import re
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx

from app import db
from app.settings import MAX_RECORD_BYTES, MAX_RECORD_HITS, optional_secret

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


_POP_LINK = re.compile(
    r'href="([^"]+\.xls)"[^>]*>\s*Prison Population on\s+(\d{2})-(\d{2})-(\d{2})',
    re.I,
)
_BOOKED = re.compile(r"^(\d{2})-(\d{2})-(\d{4})$")
_IDOC = "https://idoc.illinois.gov"
_POP_PAGE = f"{_IDOC}/reportsandstatistics/prison-population-data-sets.html"
_TAZEWELL_ROSTER = "https://sheriff.tazewell-il.gov/inmate-lookup-c/"
_MAX_XLS = 12_000_000


def population_snapshots(html: str) -> list[tuple[date, str]]:
    found: list[tuple[date, str]] = []
    for href, month, day, year in _POP_LINK.findall(html or ""):
        yy = int(year)
        full_year = 2000 + yy if yy < 80 else 1900 + yy
        try:
            stamp = date(full_year, int(month), int(day))
        except ValueError:
            continue
        url = urljoin(_IDOC + "/", href)
        if vetted_record_url(url, {"idoc.illinois.gov"}) is None:
            continue
        found.append((stamp, url))
    found.sort()
    return found


def choose_snapshots(
    snaps: list[tuple[date, str]],
    start: date | None,
    end: date | None,
) -> list[tuple[date, str]]:
    """At most the first and last published population file inside the window."""
    if not snaps:
        return []
    if start and end:
        inside = [item for item in snaps if start <= item[0] <= end]
        if len(inside) > 2:
            return [inside[0], inside[-1]]
        if inside:
            return inside
        before = [item for item in snaps if item[0] <= end]
        if before:
            return [before[-1]]
        return [snaps[0]]
    return [snaps[-1]]


def parse_population_xls(blob: bytes, query: RecordQuery, snapshot: date) -> list[dict]:
    import xlrd

    book = xlrd.open_workbook(file_contents=blob)
    sheet = book.sheet_by_index(0)
    header = None
    name_col = id_col = None
    for row_index in range(min(20, sheet.nrows)):
        labels = [str(sheet.cell_value(row_index, col)).strip().lower() for col in range(sheet.ncols)]
        if "name" in labels and "idoc #" in labels:
            header = row_index
            name_col = labels.index("name")
            id_col = labels.index("idoc #")
            break
    if header is None or name_col is None or id_col is None:
        return []
    rows: list[dict] = []
    for row_index in range(header + 1, sheet.nrows):
        name = str(sheet.cell_value(row_index, name_col)).strip()
        if not name or not _name_in(name, query):
            continue
        number = str(sheet.cell_value(row_index, id_col)).strip()
        rows.append(
            {
                "title": name,
                "detail": f"IDOC {number}, population on {snapshot.isoformat()}",
            }
        )
        if len(rows) >= MAX_RECORD_HITS:
            break
    return rows


def parse_booking_rows(
    html: str,
    query: RecordQuery,
    start: date | None,
    end: date | None,
) -> list[dict]:
    rows: list[dict] = []
    for block in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html or "", re.I | re.S):
        cells = [_plain(cell) for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", block, re.I | re.S)]
        if len(cells) < 5:
            continue
        booked = _BOOKED.fullmatch(cells[0])
        if not booked:
            continue
        try:
            day = date(int(booked.group(3)), int(booked.group(1)), int(booked.group(2)))
        except ValueError:
            continue
        if start and end and not start <= day <= end:
            continue
        title = f"{cells[3]}, {cells[4]}".strip(" ,")
        if query.last and not _name_in(title, query):
            continue
        charge = cells[9] if len(cells) > 9 else ""
        rows.append({"title": title, "detail": f"Booked {cells[0]}. {charge}".strip()})
        if len(rows) >= MAX_RECORD_HITS:
            break
    return rows


def _person(query: RecordQuery) -> str:
    if query.first:
        return f"{query.first} {query.last}"
    return query.last


def _query_link(office: str, detail: str, base: str, param: str, value: str) -> dict:
    url = f"{base}?{urlencode({param: value})}"
    return {"office": office, "kind": "link", "title": office, "detail": detail, "url": url}


_GATED = (
    ("Instagram", "INSTAGRAM_ACCESS_TOKEN", "https://www.instagram.com", "https://www.instagram.com/explore/search/keyword/", "q"),
    ("Facebook", "FACEBOOK_ACCESS_TOKEN", "https://www.facebook.com", "https://www.facebook.com/search/people/", "q"),
    ("LinkedIn", "LINKEDIN_ACCESS_TOKEN", "https://www.linkedin.com", "https://www.linkedin.com/search/results/people/", "keywords"),
    ("TikTok", "TIKTOK_ACCESS_TOKEN", "https://www.tiktok.com", "https://www.tiktok.com/search/user", "q"),
)
_OFFICER = "https://beta.ptb.illinois.gov/PTBID-Lookup/home/publicportal"
_GRAVE = "https://www.gravelocator.cem.va.gov/ngl/result"
_YOUTUBE = "https://www.youtube.com/results"


def _gated_detail(env_name: str, person: str) -> str:
    if optional_secret(env_name):
        return f"A credential is set for {person}. Rows are stored when the site answers without a human check."
    return f"Not scanned. Add {env_name} to systems.env. The rest of the search still runs."


def public_directory_links(query: RecordQuery) -> list[dict]:
    """Pages a person can open. Login-gated sites are scanned only when a credential is set."""
    person = _person(query)
    links = []
    for office, env_name, _host, base, param in _GATED:
        links.append(_query_link(office, _gated_detail(env_name, person), base, param, person))
    links.append(
        _query_link(
            "YouTube",
            f"Public videos for {person}.",
            _YOUTUBE,
            "search_query",
            person,
        )
    )
    official = (
        (
            "Illinois nurse and professional licenses",
            "IDFPR license lookup for registered nurses and other Illinois professions. Open it and prove you are human.",
            "https://online-dfpr.micropact.com/lookup/licenselookup.aspx",
        ),
        (
            "National nurse license check",
            "Nursys QuickConfirm. Open it and search the nurse there.",
            "https://www.nursys.com/LQC/LQCSearch.aspx",
        ),
    )
    links.extend(
        {"office": name, "kind": "link", "title": name, "detail": detail, "url": url}
        for name, detail, url in official
    )
    return links



def parse_officer_rows(html: str, query: RecordQuery) -> list[dict]:
    rows: list[dict] = []
    for block in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html or "", re.I | re.S):
        cells = [_plain(cell) for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", block, re.I | re.S)]
        if len(cells) < 5 or not cells[1].isdigit():
            continue
        title = " ".join(part for part in (cells[2], cells[3], cells[4]) if part)
        if query.last and not _name_in(f"{cells[4]}, {cells[2]}", query):
            continue
        rows.append(
            {
                "title": title,
                "detail": f"PTB {cells[1]}",
                "url": f"https://beta.ptb.illinois.gov/PTBID-Lookup/home/details?ptbId={cells[1]}",
            }
        )
        if len(rows) >= MAX_RECORD_HITS:
            break
    return rows


def parse_grave_rows(html: str, query: RecordQuery) -> list[dict]:
    if "No Results were found" in (html or ""):
        return []
    names = re.findall(
        r"Name:\s*</div>\s*</th>\s*<td[^>]*>\s*<div[^>]*>\s*([^<]+)",
        html or "",
        re.I,
    )
    deaths = re.findall(
        r"Date of Death:\s*</div>\s*</th>\s*<td[^>]*>\s*<div[^>]*>\s*([^<]+)",
        html or "",
        re.I,
    )
    rows: list[dict] = []
    for index, name in enumerate(names):
        title = " ".join(name.split())
        if query.last and not _name_in(title, query):
            continue
        died = " ".join(deaths[index].split()) if index < len(deaths) else ""
        rows.append({"title": title, "detail": f"Died {died}".strip(), "url": "https://www.gravelocator.cem.va.gov/ngl/"})
        if len(rows) >= MAX_RECORD_HITS:
            break
    return rows


def parse_youtube_rows(html: str) -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    pattern = re.compile(
        r'"videoId":"([\w-]{11})"(?:(?!"videoRenderer").){0,900}"title":\{"runs":\[\{"text":"((?:\\.|[^"\\]){1,160})"',
    )
    for video_id, title in pattern.findall(html or ""):
        if video_id in seen:
            continue
        seen.add(video_id)
        clean = title.replace("\\u0026", "&").replace("\\/", "/")
        rows.append(
            {
                "title": clean,
                "detail": "Public video",
                "url": f"https://www.youtube.com/watch?v={video_id}",
            }
        )
        if len(rows) >= MAX_RECORD_HITS:
            break
    return rows


def _human_wall(html: str, final_url: str = "") -> bool:
    low = (html or "").lower()
    final = (final_url or "").lower()
    if any(part in final for part in ("/accounts/login", "/login", "/uas/login", "/checkpoint")):
        return True
    if "recaptcha_v3_sitekey" in low and "videorenderer" in low:
        low = low.replace("recaptcha_v3_sitekey", "")
    return any(mark in low for mark in ("g-recaptcha", "hcaptcha", "cf-challenge", "verify you are human", "data-sitekey"))


def _auth_headers(secret: str) -> dict[str, str]:
    if "=" in secret:
        return {"Cookie": secret}
    return {"Authorization": f"Bearer {secret}"}


def manual_links(query: RecordQuery) -> list[dict]:
    who = query.label()
    note = f"Search {who}. Open the page and prove you are human."
    links = [
        {
            "office": name,
            "kind": "link",
            "title": name,
            "detail": note,
            "url": f"{origin}/Search/",
        }
        for name, origin in PROPERTY_ORIGINS
    ]
    links.extend(public_directory_links(query))
    links.extend(
        {
            "office": name,
            "kind": "link",
            "title": name,
            "detail": note,
            "url": url,
        }
        for name, url in COURT_PAGES
    )
    links.append(
        {
            "office": "Peoria County warrants",
            "kind": "link",
            "title": "Peoria County warrants",
            "detail": note,
            "url": "https://www.peoriacounty.gov/Admin/FormCenter/Home/CustomViewPartial/48",
        }
    )
    links.append(
        {
            "office": "Woodford County jail",
            "kind": "link",
            "title": "Woodford County jail",
            "detail": "The jail publishes a search form, not a dated roster. Open it and prove you are human.",
            "url": "http://inmates.bluhorse.com/default.aspx?ID=WCCF",
        }
    )
    links.extend(
        {
            "office": name,
            "kind": "link",
            "title": name,
            "detail": reason,
            "url": url,
        }
        for name, url, reason in NOT_QUERIED
        if name not in {"Woodford County jail", "Illinois professional licenses"}
    )
    return links


def _window(date_start: str, date_end: str) -> tuple[date | None, date | None]:
    def one(value: str) -> date | None:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value or ""):
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None

    return one(date_start), one(date_end)




_CHAT = (
    ("Telegram", "TELEGRAM_BOT_TOKEN", "https://t.me/", "Telegram has no public name index. A bot token can open one known @username, not every chat."),
    ("Discord", "DISCORD_BOT_TOKEN", "https://discord.com/", "Discord has no public directory. A bot token searches only a server in DISCORD_GUILD_ID."),
    ("Slack", "SLACK_BOT_TOKEN", "https://slack.com/", "Slack has no public directory. A bot token searches only that workspace."),
    ("Signal", "", "https://signal.org/", "Signal has no public name search, so it is not scanned."),
    ("WhatsApp", "", "https://www.whatsapp.com/", "WhatsApp has no public name search, so it is not scanned."),
)


def parse_discord_members(payload: object, query: RecordQuery) -> list[dict]:
    if not isinstance(payload, list):
        return []
    rows: list[dict] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        name = str(user.get("global_name") or item.get("nick") or user.get("username") or "").strip()
        handle = str(user.get("username") or "")
        if query.last and not (_name_in(name, query) or query.last.lower() in handle.lower()):
            continue
        user_id = str(user.get("id") or "")
        rows.append(
            {
                "title": name or handle,
                "detail": f"@{handle}" if handle else "Discord member",
                "url": f"https://discord.com/users/{user_id}" if user_id else "https://discord.com/",
            }
        )
        if len(rows) >= MAX_RECORD_HITS:
            break
    return rows


def parse_telegram_chat(payload: object) -> dict | None:
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    username = str(result.get("username") or "").strip()
    title = str(result.get("title") or "").strip()
    if not title:
        title = " ".join(part for part in (result.get("first_name"), result.get("last_name")) if part).strip()
    if not title and not username:
        return None
    return {
        "title": title or username,
        "detail": f"@{username}" if username else str(result.get("type") or "Telegram"),
        "url": f"https://t.me/{username}" if username else "https://t.me/",
    }


def parse_slack_users(payload: object, query: RecordQuery) -> list[dict]:
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return []
    rows: list[dict] = []
    members = payload.get("members") if isinstance(payload.get("members"), list) else []
    for member in members:
        if not isinstance(member, dict) or member.get("deleted") or member.get("is_bot"):
            continue
        profile = member.get("profile") if isinstance(member.get("profile"), dict) else {}
        name = str(profile.get("real_name") or member.get("name") or "").strip()
        if query.last and not _name_in(name, query):
            continue
        rows.append(
            {
                "title": name,
                "detail": str(profile.get("display_name") or member.get("name") or ""),
                "url": "https://slack.com/",
            }
        )
        if len(rows) >= MAX_RECORD_HITS:
            break
    return rows


async def _scan_open_sources(client, owner_key: str, job_id: str, query: RecordQuery) -> int:
    found = 0
    person = _person(query)
    officer_url = f"{_OFFICER}?{urlencode({'LastName': query.last, 'FirstName': query.first})}"
    officer = await _exchange(client, "GET", officer_url, {"beta.ptb.illinois.gov"})
    officer_rows = parse_officer_rows(officer.text, query) if officer is not None and officer.status_code == 200 else []
    if officer_rows:
        for row in officer_rows:
            db.insert_record_hit(owner_key, job_id, {"office": "Illinois police officer certification", "kind": "hit", **row})
            found += 1
    else:
        _note(owner_key, job_id, "Illinois police officer certification", _OFFICER, f"No public officer row for {person}.")

    grave = await _exchange(
        client,
        "POST",
        _GRAVE,
        {"www.gravelocator.cem.va.gov"},
        data={"nglOrUrn": "1", "lastName": query.last, "firstName": query.first, "middleName": "", "p_birthYY": "", "p_deathYY": "", "cemno": ""},
        headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": "https://www.gravelocator.cem.va.gov/ngl/"},
    )
    grave_rows = parse_grave_rows(grave.text, query) if grave is not None and grave.status_code == 200 else []
    if grave_rows:
        for row in grave_rows:
            db.insert_record_hit(owner_key, job_id, {"office": "Veterans gravesite locator", "kind": "hit", **row})
            found += 1
    elif grave is not None and "No Results were found" in grave.text:
        _note(owner_key, job_id, "Veterans gravesite locator", "https://www.gravelocator.cem.va.gov/ngl/", f"No burial record for {person}.")
    else:
        _note(owner_key, job_id, "Veterans gravesite locator", "https://www.gravelocator.cem.va.gov/ngl/", "The gravesite index did not answer.")

    watch_url = f"{_YOUTUBE}?{urlencode({'search_query': person})}"
    watch = await _exchange(client, "GET", watch_url, {"www.youtube.com"}, max_bytes=3_000_000)
    if watch is None or watch.status_code != 200:
        _note(owner_key, job_id, "YouTube", watch_url, "YouTube did not answer.")
    elif "unusual traffic" in watch.text.lower():
        _note(owner_key, job_id, "YouTube", watch_url, "YouTube asked for a human check, so it was not scanned.")
    else:
        videos = parse_youtube_rows(watch.text)
        if videos:
            for row in videos:
                db.insert_record_hit(owner_key, job_id, {"office": "YouTube", "kind": "hit", **row})
                found += 1
        else:
            _note(owner_key, job_id, "YouTube", watch_url, f"No public video title for {person}.")

    for office, env_name, host, base, param in _GATED:
        page = f"{base}?{urlencode({param: person})}"
        secret = optional_secret(env_name)
        if not secret:
            continue
        opened = await _exchange(
            client,
            "GET",
            page,
            {host.removeprefix("https://")},
            headers=_auth_headers(secret),
        )
        if opened is None or opened.status_code != 200:
            _note(owner_key, job_id, office, page, f"{env_name} is set, but the site did not answer. The rest of the search continued.")
            continue
        final = str(opened.url)
        if _human_wall(opened.text, final):
            _note(owner_key, job_id, office, page, "The site still asked for a human check, so it was not scanned.")
            continue
        if person.lower() not in _plain(opened.text).lower():
            _note(owner_key, job_id, office, page, f"Signed in, and no public row named {person} was in the page.")
            continue
        db.insert_record_hit(
            owner_key,
            job_id,
            {
                "office": office,
                "kind": "hit",
                "title": person,
                "detail": f"Public page returned for {person}.",
                "url": page,
            },
        )
        found += 1
    found += await _scan_chats(client, owner_key, job_id, query)
    return found



async def _scan_chats(client, owner_key: str, job_id: str, query: RecordQuery) -> int:
    found = 0
    person = _person(query)
    for office, env_name, url, reason in _CHAT:
        if not env_name:
            _note(owner_key, job_id, office, url, reason)
            continue
        if not optional_secret(env_name):
            _note(owner_key, job_id, office, url, f"Not scanned. Add {env_name} to systems.env. {reason}")
    telegram = optional_secret("TELEGRAM_BOT_TOKEN")
    if telegram:
        handle = query.last if not query.first and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,30}", query.last) else ""
        if not handle:
            _note(owner_key, job_id, "Telegram", "https://t.me/", "The bot token is set. Telegram cannot search every chat by a real name. Leave the first name empty and put a public @username in the last name.")
        else:
            opened = await _exchange(
                client,
                "GET",
                f"https://api.telegram.org/bot{telegram}/getChat?{urlencode({'chat_id': '@' + handle})}",
                {"api.telegram.org"},
            )
            parsed = None
            if opened is not None and opened.status_code == 200:
                try:
                    parsed = parse_telegram_chat(opened.json())
                except Exception:
                    parsed = None
            if parsed:
                db.insert_record_hit(owner_key, job_id, {"office": "Telegram", "kind": "hit", **parsed})
                found += 1
            else:
                _note(owner_key, job_id, "Telegram", f"https://t.me/{handle}", "The bot token is set, and that @username did not open.")
    discord = optional_secret("DISCORD_BOT_TOKEN")
    guild = os.environ.get("DISCORD_GUILD_ID", "").strip()
    if discord and not guild.isdigit():
        _note(owner_key, job_id, "Discord", "https://discord.com/", "DISCORD_BOT_TOKEN is set. Add the numeric DISCORD_GUILD_ID of a server the bot is in.")
    elif discord:
        opened = await _exchange(
            client,
            "GET",
            f"https://discord.com/api/v10/guilds/{guild}/members/search?{urlencode({'query': query.last, 'limit': '10'})}",
            {"discord.com"},
            headers={"Authorization": discord if discord.startswith("Bot ") else f"Bot {discord}"},
        )
        if opened is None or opened.status_code != 200:
            _note(owner_key, job_id, "Discord", "https://discord.com/", "The Discord token was rejected or that server did not answer.")
        else:
            try:
                rows = parse_discord_members(opened.json(), query)
            except Exception:
                rows = []
            if rows:
                for row in rows:
                    db.insert_record_hit(owner_key, job_id, {"office": "Discord", "kind": "hit", **row})
                    found += 1
            else:
                _note(owner_key, job_id, "Discord", "https://discord.com/", f"No member named {person} in that server.")
    slack = optional_secret("SLACK_BOT_TOKEN")
    if slack:
        opened = await _exchange(
            client,
            "GET",
            "https://slack.com/api/users.list?limit=200",
            {"slack.com"},
            headers=_auth_headers(slack),
        )
        if opened is None or opened.status_code != 200:
            _note(owner_key, job_id, "Slack", "https://slack.com/", "The Slack token was rejected.")
        else:
            try:
                rows = parse_slack_users(opened.json(), query)
            except Exception:
                rows = []
            if rows:
                for row in rows:
                    db.insert_record_hit(owner_key, job_id, {"office": "Slack", "kind": "hit", **row})
                    found += 1
            else:
                _note(owner_key, job_id, "Slack", "https://slack.com/", f"No workspace member named {person}.")
    return found


async def sweep_records(
    owner_key: str,
    job_id: str,
    query: RecordQuery,
    *,
    date_start: str = "",
    date_end: str = "",
    client: httpx.AsyncClient | None = None,
    pause: float = 0.35,
) -> None:
    links = manual_links(query)
    start_day, end_day = _window(date_start, date_end)
    run_id = db.create_record_run(owner_key, job_id, query.label(), len(links) + 2)
    if run_id is None:
        return
    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(30.0), follow_redirects=False, headers={"User-Agent": _UA})
    found = 0
    try:
        for link in links:
            db.insert_record_hit(owner_key, job_id, link)
        catalog = await _exchange(client, "GET", _POP_PAGE, {"idoc.illinois.gov"})
        snaps = []
        if catalog is not None and catalog.status_code == 200:
            snaps = choose_snapshots(population_snapshots(catalog.text), start_day, end_day)
        if not snaps:
            _note(owner_key, job_id, "Illinois prisons", _POP_PAGE, "The population file list did not answer.")
        for snapshot, url in snaps:
            opened = await _exchange(client, "GET", url, {"idoc.illinois.gov"}, max_bytes=_MAX_XLS)
            matches = []
            if opened is not None and opened.status_code == 200 and opened.content[:4] != b"<htm":
                try:
                    matches = parse_population_xls(opened.content, query, snapshot)
                except Exception:
                    logger.exception("prison file could not be read")
                    matches = []
            if matches:
                for row in matches:
                    db.insert_record_hit(
                        owner_key,
                        job_id,
                        {
                            "office": "Illinois prisons",
                            "kind": "hit",
                            "title": row["title"],
                            "detail": row["detail"],
                            "url": url,
                        },
                    )
                    found += 1
            else:
                _note(
                    owner_key,
                    job_id,
                    "Illinois prisons",
                    url,
                    f"No {query.last} in the population file for {snapshot.isoformat()}.",
                )
        roster = await _exchange(client, "GET", _TAZEWELL_ROSTER, {"sheriff.tazewell-il.gov"})
        bookings = []
        if roster is not None and roster.status_code == 200:
            bookings = parse_booking_rows(roster.text, query, start_day, end_day)
        if bookings:
            for row in bookings:
                db.insert_record_hit(
                    owner_key,
                    job_id,
                    {
                        "office": "Tazewell County custody",
                        "kind": "hit",
                        "title": row["title"],
                        "detail": row["detail"],
                        "url": _TAZEWELL_ROSTER,
                    },
                )
                found += 1
        else:
            _note(
                owner_key,
                job_id,
                "Tazewell County custody",
                _TAZEWELL_ROSTER,
                "No booking in the published roster matched the name and dates.",
            )
        found += await _scan_open_sources(client, owner_key, job_id, query)
        if pause:
            import asyncio

            await asyncio.sleep(pause)
        db.update_record_run(
            run_id,
            status="completed",
            done=len(links) + 2,
            message=f"{found} rows from public files. Login-gated sites are named when they were skipped.",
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


async def _exchange(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    hosts: set[str],
    *,
    max_bytes: int | None = None,
    **kwargs,
) -> httpx.Response | None:
    current = vetted_record_url(url, hosts)
    if not current:
        return None
    limit = max_bytes or MAX_RECORD_BYTES
    for _ in range(3):
        response = await client.request(method, current, **kwargs)
        if len(response.content) > limit:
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
