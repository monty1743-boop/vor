"""Turn the search form into X query strings and date windows.

Date bounds are not written as since: or until:. This X product rejects
those operators. Each window's dates travel as start_time and end_time.
"""

from __future__ import annotations

import calendar
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from urllib.parse import urlencode, urlsplit

from app.settings import MAX_CHUNKS, MAX_QUERY_CHARS, MAX_RANGE_DAYS, valid_handle

_SIMPLE = re.compile(r"[#@]?[A-Za-z0-9_]{1,40}")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SINCE_UNTIL = re.compile(r"\b(?:since|until):\d{4}-\d{2}-\d{2}\b")
_GEOCODE = re.compile(
    r"geocode:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(\d+(?:\.\d+)?)(mi|km)\b"
)
_WEB_OPERATORS = (
    (re.compile(r"(?<!\w)filter:nativeretweets\b"), "is:retweet"),
    (re.compile(r"(?<!\w)filter:replies\b"), "is:reply"),
    (re.compile(r"(?<!\w)filter:media\b"), "has:media"),
    (re.compile(r"(?<!\w)filter:links\b"), "has:links"),
)

_ENGINES = (
    ("Google", "https://www.google.com/search", "q", "www.google.com"),
    ("Bing", "https://www.bing.com/search", "q", "www.bing.com"),
    ("Yandex", "https://yandex.com/search/", "text", "yandex.com"),
)


@dataclass
class Chunk:
    index: int
    since: str
    until: str
    label: str
    query: str


@dataclass
class BuiltQuery:
    query: str = ""
    chunks: list[Chunk] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    config: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload.pop("config", None)
        return payload


def parse_config(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("The search form has to be an object.")

    def text(key: str, limit: int) -> str:
        value = payload.get(key, "")
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{key.replace('_', ' ')} must be text.")
        value = value.strip()
        if len(value) > limit:
            raise ValueError(f"{key.replace('_', ' ')} is too long.")
        return value

    def flag(key: str, default: bool = False) -> bool:
        if key not in payload or payload[key] is None:
            return default
        value = payload[key]
        if isinstance(value, bool):
            return value
        raise ValueError(f"{key.replace('_', ' ')} must be true or false.")

    chunk = text("chunk_size", 16) or "weekly"
    if chunk not in {"daily", "weekly", "monthly"}:
        raise ValueError("Chunk size must be daily, weekly, or monthly.")
    unit = text("radius_unit", 4) or "mi"
    if unit not in {"mi", "km"}:
        raise ValueError("Radius unit must be mi or km.")

    return {
        "keywords_all": text("keywords_all", 400),
        "keywords_any": text("keywords_any", 400),
        "exact_phrase": text("exact_phrase", 200),
        "exclude": text("exclude", 300),
        "date_start": text("date_start", 10),
        "date_end": text("date_end", 10),
        "chunk_size": chunk,
        "latitude": text("latitude", 20),
        "longitude": text("longitude", 20),
        "radius": text("radius", 12),
        "radius_unit": unit,
        "from_handles": text("from_handles", 240),
        "to_handles": text("to_handles", 240),
        "mention_handles": text("mention_handles", 240),
        "exclude_retweets": flag("exclude_retweets", True),
        "replies_only": flag("replies_only", False),
        "has_media": flag("has_media", False),
        "include_links": flag("include_links", False),
        "use_raw": flag("use_raw", False),
        "raw_query": text("raw_query", MAX_QUERY_CHARS),
        "search_x": flag("search_x", True),
        "search_wayback": flag("search_wayback", False),
        "search_commoncrawl": flag("search_commoncrawl", False),
        "archive_handles": text("archive_handles", 400),
        "archive_keywords": text("archive_keywords", 300),
        "scan_html": flag("scan_html", False),
        "record_last": text("record_last", 80),
        "record_first": text("record_first", 80),
        "record_house": text("record_house", 12),
        "record_street": text("record_street", 80),
    }


def build(config: dict) -> BuiltQuery:
    warnings: list[str] = []
    errors: list[str] = []
    search_x = bool(config.get("search_x", True))
    search_wayback = bool(config.get("search_wayback"))
    search_cc = bool(config.get("search_commoncrawl"))
    if config.get("use_raw") and config.get("raw_query"):
        base = _collapse(config["raw_query"])
        warnings.append("Edited X text is kept. Dates are sent separately, not as since: or until:.")
    else:
        base, structured_warnings = _structured(config)
        warnings.extend(structured_warnings)

    start, end, date_errors = _dates(config.get("date_start", ""), config.get("date_end", ""))
    needs_dates = search_x or search_wayback or search_cc
    typed_dates = bool(config.get("date_start") or config.get("date_end"))
    if needs_dates or typed_dates:
        errors.extend(date_errors)
    stripped = _collapse(_SINCE_UNTIL.sub(" ", base))
    if search_x and not _substantive(stripped):
        errors.append("Add a keyword, phrase, place, or account for X.")

    full = stripped
    chunks: list[Chunk] = []
    if search_x and start and end and not date_errors:
        span = (end - start).days + 1
        if span > MAX_RANGE_DAYS:
            errors.append("That range is longer than 12 years. Shorten it.")
        else:
            windows = list(_windows(start, end, config.get("chunk_size", "weekly")))
            if len(windows) > MAX_CHUNKS:
                errors.append(
                    f"That range splits into {len(windows)} windows. "
                    f"The cap is {MAX_CHUNKS}. Choose a wider chunk, or shorten the dates."
                )
            else:
                for index, (since, until) in enumerate(windows):
                    chunks.append(
                        Chunk(
                            index=index,
                            since=since.isoformat(),
                            until=until.isoformat(),
                            label=_label(since, until),
                            query=stripped,
                        )
                    )
                full = stripped

    full = to_api_query(full)
    chunks = [
        Chunk(
            index=chunk.index,
            since=chunk.since,
            until=chunk.until,
            label=chunk.label,
            query=to_api_query(chunk.query),
        )
        for chunk in chunks
    ]

    if search_x and len(full) > MAX_QUERY_CHARS:
        errors.append("The query is too long for X search. Shorten the keyword list.")

    if search_wayback or search_cc:
        handle_source = (config.get("archive_handles") or "").strip() or config.get("from_handles") or ""
        handles, skipped = _handles(handle_source)
        warnings.extend(skipped)
        if not handles:
            errors.append("Add handles for the archive sweep.")
        keyword_text = (config.get("archive_keywords") or "").strip()
        if config.get("scan_html") and search_wayback and not (keyword_text or keywords_from_config(config)):
            warnings.append("The HTML scan needs keywords, so archived pages stay closed.")

    record_last = (config.get("record_last") or "").strip()
    record_bits = (
        record_last,
        (config.get("record_first") or "").strip(),
        (config.get("record_house") or "").strip(),
        (config.get("record_street") or "").strip(),
    )
    if any(record_bits):
        from app.records import parse_query

        parsed = parse_query(
            {
                "last": config.get("record_last") or "",
                "first": config.get("record_first") or "",
                "house": config.get("record_house") or "",
                "street": config.get("record_street") or "",
            }
        )
        if isinstance(parsed, str):
            errors.append(parsed)

    if not search_x and not search_wayback and not search_cc and not record_last:
        errors.append("Check X or an archive, or enter a last name for public records.")

    return BuiltQuery(query=full, chunks=chunks, warnings=warnings, errors=errors, config=config)


def keywords_from_config(config: dict) -> list[str]:
    words: list[str] = []
    phrase = (config.get("exact_phrase") or "").strip()
    if phrase:
        words.append(phrase)
    words.extend(_split_ws(config.get("keywords_all") or ""))
    words.extend(_split_comma(config.get("keywords_any") or ""))
    seen: set[str] = set()
    unique: list[str] = []
    for word in words:
        key = word.casefold()
        if key and key not in seen:
            seen.add(key)
            unique.append(word[:60])
    return unique[:8]


def external_dorks(
    handles: list[str],
    keywords: list[str],
    date_start: str,
    date_end: str,
    *,
    total_handles: int | None = None,
) -> dict:
    clean = [h for h in handles if valid_handle(h)][:8]
    omitted = max(0, (total_handles if total_handles is not None else len(handles)) - len(clean))
    safe_words = [_collapse(word)[:60] for word in keywords if _collapse(word)][:8]
    start = date_start if _DATE.fullmatch(date_start or "") else ""
    end = date_end if _DATE.fullmatch(date_end or "") else ""
    links: list[dict] = []
    scopes: list[tuple[str, list[str]]] = [("All handles" if clean else "site:twitter.com", clean)]
    if len(clean) <= 6:
        scopes.extend((f"@{handle}", [handle]) for handle in clean)
    for label, group in scopes:
        text = _dork_text(group, safe_words, start, end)
        for engine, base, param, host in _ENGINES:
            url = f"{base}?{urlencode({param: text})}"
            parts = urlsplit(url)
            if parts.scheme != "https" or (parts.hostname or "") != host:
                continue
            links.append({"engine": engine, "label": label, "url": url})
    return {"handles": clean, "omitted": omitted, "links": links}


def _structured(config: dict) -> tuple[str, list[str]]:
    warnings: list[str] = []
    parts: list[str] = []
    all_terms = [literal(term) for term in _split_ws(config["keywords_all"])]
    parts.extend(term for term in all_terms if term)
    any_group = _or_group([literal(term) for term in _split_comma(config["keywords_any"])])
    if any_group:
        parts.append(any_group)
    phrase = " ".join(config["exact_phrase"].replace('"', " ").split())
    if phrase:
        parts.append(f'"{phrase}"')
    for term in _split_comma(config["exclude"]):
        lit = literal(term.lstrip("-"))
        if lit:
            parts.append(f"-{lit}")

    for field_name, prefix in (
        ("from_handles", "from:"),
        ("to_handles", "to:"),
        ("mention_handles", "@"),
    ):
        handles, skipped = _handles(config[field_name])
        warnings.extend(skipped)
        group = _or_group([f"{prefix}{handle}" for handle in handles])
        if group:
            parts.append(group)

    geo, geo_warnings = _geocode(config)
    warnings.extend(geo_warnings)
    if geo:
        parts.append(geo)

    if config["exclude_retweets"]:
        parts.append("-is:retweet")
    if config["replies_only"]:
        parts.append("is:reply")
    if config["has_media"]:
        parts.append("has:media")
    if config["include_links"]:
        parts.append("has:links")
    return _collapse(" ".join(parts)), warnings


def _geocode(config: dict) -> tuple[str, list[str]]:
    lat_raw, lon_raw, radius_raw = config["latitude"], config["longitude"], config["radius"]
    if not any((lat_raw, lon_raw, radius_raw)):
        return "", []
    if not all((lat_raw, lon_raw, radius_raw)):
        return "", ["Geocode needs latitude, longitude, and radius together."]
    try:
        lat = float(lat_raw)
        lon = float(lon_raw)
        radius = float(radius_raw)
    except ValueError:
        return "", ["Latitude, longitude, and radius have to be numbers."]
    if math.isnan(lat) or math.isnan(lon) or math.isnan(radius):
        return "", ["Latitude, longitude, and radius have to be numbers."]
    if math.isinf(lat) or math.isinf(lon) or math.isinf(radius):
        return "", ["Latitude, longitude, and radius have to be numbers."]
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return "", ["Those coordinates are outside the map."]
    if not 0 < radius <= 25000:
        return "", ["Radius has to be greater than 0 and at most 25000."]
    unit = config["radius_unit"]
    miles = radius if unit == "mi" else radius * 0.621371192
    if miles >= 25:
        return "", ["X search accepts a radius under 25 miles."]
    return f"point_radius:[{_trim(lon)} {_trim(lat)} {_trim(radius)}{unit}]", []


def _handles(value: str) -> tuple[list[str], list[str]]:
    found: list[str] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,]+", value.strip()):
        handle = part.lstrip("@").strip()
        if not handle:
            continue
        if valid_handle(handle):
            key = handle.casefold()
            if key not in seen:
                seen.add(key)
                found.append(handle)
        else:
            warnings.append(f"Skipped '{part}'. Handles are 1–15 letters, numbers, or underscores.")
    return found, warnings


def literal(term: str) -> str:
    cleaned = " ".join(term.replace('"', " ").split())
    if not cleaned:
        return ""
    if _SIMPLE.fullmatch(cleaned):
        return cleaned
    return f'"{cleaned}"'


def _or_group(bits: list[str]) -> str:
    bits = [bit for bit in bits if bit]
    if not bits:
        return ""
    if len(bits) == 1:
        return bits[0]
    return "(" + " OR ".join(bits) + ")"


def _split_ws(value: str) -> list[str]:
    return [part for part in value.split() if part]


def _split_comma(value: str) -> list[str]:
    if "," in value:
        return [part.strip() for part in value.split(",") if part.strip()]
    return _split_ws(value)


def _dates(start_raw: str, end_raw: str) -> tuple[date | None, date | None, list[str]]:
    if not start_raw and not end_raw:
        return None, None, ["Choose a start date and an end date."]
    errors: list[str] = []
    start = _parse_date(start_raw)
    end = _parse_date(end_raw)
    if start_raw and not start:
        errors.append("Start date must be YYYY-MM-DD.")
    if end_raw and not end:
        errors.append("End date must be YYYY-MM-DD.")
    if not start_raw or not end_raw:
        if not errors:
            errors.append("Choose a start date and an end date.")
    if start and end and end < start:
        errors.append("The end date is before the start date.")
    if errors:
        return None, None, errors
    return start, end, []


def _parse_date(value: str) -> date | None:
    if not _DATE.fullmatch(value or ""):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _windows(start: date, end_inclusive: date, size: str):
    end_exclusive = end_inclusive + timedelta(days=1)
    cursor = start
    while cursor < end_exclusive:
        if size == "daily":
            nxt = cursor + timedelta(days=1)
        elif size == "monthly":
            nxt = _add_months(cursor, 1)
        else:
            nxt = cursor + timedelta(days=7)
        nxt = min(nxt, end_exclusive)
        yield cursor, nxt
        cursor = nxt


def _add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _with_dates(base: str, since: date, until_exclusive: date) -> str:
    """Dates stay off the query string. since and until are kept for callers."""
    del since, until_exclusive
    return _collapse(_SINCE_UNTIL.sub(" ", base))


def _label(since: date, until_exclusive: date) -> str:
    last = until_exclusive - timedelta(days=1)
    if since == last:
        return since.strftime("%d %b %Y")
    if since.year == last.year:
        return f"{since.strftime('%d %b')} – {last.strftime('%d %b %Y')}"
    return f"{since.strftime('%d %b %Y')} – {last.strftime('%d %b %Y')}"


def to_api_query(query: str) -> str:
    """Website operators become the ones full-archive search accepts.

    since: and until: are removed. This product rejects them. The caller
    sends start_time and end_time instead.
    """
    text = _SINCE_UNTIL.sub(" ", query or "")
    for pattern, replacement in _WEB_OPERATORS:
        text = pattern.sub(replacement, text)

    def _point(match: re.Match[str]) -> str:
        lat, lon, radius, unit = match.group(1), match.group(2), match.group(3), match.group(4)
        return f"point_radius:[{lon} {lat} {radius}{unit}]"

    return _collapse(_GEOCODE.sub(_point, text))


def _substantive(query: str) -> bool:
    without_filters = re.sub(r"-?(?:filter:\w+|is:\w+|has:\w+)", " ", query)
    return bool(without_filters.strip())


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _trim(number: float) -> str:
    text = f"{number:.5f}".rstrip("0").rstrip(".")
    return text or "0"


def _dork_text(handles: list[str], keywords: list[str], date_start: str, date_end: str) -> str:
    if handles:
        site = "(" + " OR ".join(f"site:twitter.com/{handle}" for handle in handles) + ")"
    else:
        site = "site:twitter.com"
    words = " ".join(f'"{word}"' if " " in word else word for word in keywords)
    dates = ""
    if date_start:
        dates += f" after:{date_start}"
    if date_end:
        dates += f" before:{date_end}"
    text = _collapse(f"{site} {words}{dates}")
    if len(text) <= 500:
        return text
    return text[:500].rsplit(" ", 1)[0]
