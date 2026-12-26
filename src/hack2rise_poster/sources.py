"""Source loaders: published Google Sheet CSV or an RSS/Atom feed, both normalized to Item.

All source text is untrusted: it is only ever treated as data.
"""

from __future__ import annotations

import csv
import html
import io
import logging
import re
import time
from datetime import UTC, datetime, tzinfo
from html.parser import HTMLParser
from pathlib import Path

import feedparser
import requests

from .adapters.base import make_session, request_with_retry
from .config import Config, ConfigError, env, redact, resolve_tz
from .facts import parse_when
from .models import Item, item_id_for

log = logging.getLogger("hack2rise_poster")

SHEET_REQUIRED = ("rank", "title", "url")
SHEET_ALIASES = {
    "link": "url",
    "href": "url",
    "item_url": "url",
    "headline": "title",
    "name": "title",
    "description": "summary",
    "desc": "summary",
    "details": "summary",
    "image": "image_url",
    "img": "image_url",
    "imageurl": "image_url",
    "image_link": "image_url",
    "poster": "image_url",
    "poster_url": "image_url",
    "poster_image": "image_url",
    "poster_link": "image_url",
    "video": "video_url",
    "videourl": "video_url",
    "video_link": "video_url",
    "clip": "video_url",
    "clip_url": "video_url",
    "reel": "video_url",
    "short": "video_url",
    "tags": "hashtags",
    "hashtag": "hashtags",
    # event facts; the camelCase names are the Hack2Rise site's own JSON field names
    "last_date": "deadline",
    "registration_deadline": "deadline",
    "registrationdeadline": "deadline",
    "reg_deadline": "deadline",
    "register_by": "deadline",
    "apply_by": "deadline",
    "closes": "deadline",
    "closing_date": "deadline",
    "due_date": "deadline",
    "event_date": "event_date",
    "eventstartdate": "event_date",
    "event_start": "event_date",
    "start_date": "event_date",
    "dates": "event_date",
    "event_dates": "event_date",
    "event_mode": "mode",
    "format": "mode",
    "online_offline": "mode",
    "locationname": "location",
    "city": "location",
    "venue": "location",
    "place": "location",
    "teamsizetext": "team_size",
    "team": "team_size",
    "team_members": "team_size",
    "prizes": "prize",
    "prize_pool": "prize",
    "prizepooltotal": "prize",
    "rewards": "prize",
    "reward": "prize",
    "organiser": "organizer",
    "host": "organizer",
    "hosted_by": "organizer",
    "organisation": "organizer",
    "organization": "organizer",
    "position": "rank",
    "#": "rank",
    "no": "rank",
    "sl_no": "rank",
}
_IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)
_PUBLISHED_RE = re.compile(
    r"^(https://docs\.google\.com/spreadsheets/d/(?:e/)?[A-Za-z0-9_-]+)/pub(?:html)?(?=[?#]|$)"
)
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


class SourceError(Exception):
    """The source could not be read or contains nothing usable."""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("br", "p", "div", "li"):
            self.parts.append(" ")


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(value)
        parser.close()
        text = "".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value)
    return " ".join(html.unescape(text).split())


def decode_body(data: bytes) -> str:
    """Google Sheets CSV may arrive without a charset; it is UTF-8. Never trust requests' latin-1 guess."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _valid_url(url: str) -> bool:
    return bool(re.match(r"^https?://[^\s<>\"']+$", url or ""))


def normalize_sheet_url(url: str) -> str:
    """Accept a normal sheet link too: turn /edit links into the CSV export link (sheet must be link-shared)."""
    if "output=csv" in url or "format=csv" in url:
        return url
    published = _PUBLISHED_RE.match(url)
    if published:  # published as a web page: the same link serves CSV with output=csv
        page_gid = re.search(r"[#&?]gid=(\d+)", url)
        tab = f"gid={page_gid.group(1)}&single=true&" if page_gid else ""
        return f"{published.group(1)}/pub?{tab}output=csv"
    match = re.match(r"^https://docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)", url)
    if not match or match.group(1) == "e":
        return url
    gid = re.search(r"[#&?]gid=(\d+)", url)
    export = f"https://docs.google.com/spreadsheets/d/{match.group(1)}/export?format=csv"
    return export + (f"&gid={gid.group(1)}" if gid else "")


def normalize_image_url(url: str | None) -> str | None:
    """Turn Google Drive 'share' links (a web page) into direct image downloads."""
    if not url or not _valid_url(url):
        return None
    drive = re.match(r"^https://drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:[^#]*&)?id=)([A-Za-z0-9_-]+)", url)
    if drive:
        return f"https://drive.google.com/uc?export=download&id={drive.group(1)}"
    return url


def parse_hashtags(value: str | None) -> list[str]:
    tags: list[str] = []
    for raw in re.split(r"[,;\s]+", value or ""):
        tag = re.sub(r"[^\w]", "", raw.lstrip("#"))
        if tag and not tag.isdigit() and tag.lower() not in {t.lower() for t in tags}:
            tags.append(tag)
    return tags[:5]


# ---------------------------------------------------------------- RSS


def _image_from_entry(entry: dict, raw_html: str) -> str | None:
    for key in ("media_content", "media_thumbnail"):
        for media in entry.get(key) or []:
            url = media.get("url")
            medium = media.get("medium")
            mtype = media.get("type") or ""
            if url and (medium in (None, "image") or mtype.startswith("image/")) and _valid_url(url):
                return url
    for enclosure in entry.get("enclosures") or []:
        href = enclosure.get("href") or enclosure.get("url")
        if href and (enclosure.get("type") or "").startswith("image/") and _valid_url(href):
            return href
    match = _IMG_RE.search(raw_html or "")
    if match and _valid_url(match.group(1)):
        return match.group(1)
    return None


def parse_rss(content: bytes | str, limit: int = 10) -> list[Item]:
    parsed = feedparser.parse(content)
    entries = list(parsed.entries)
    if not entries:
        if parsed.bozo:
            raise SourceError(f"feed could not be parsed: {parsed.get('bozo_exception')}")
        raise SourceError("feed has no entries")

    def stamp(entry: dict) -> time.struct_time | None:
        return entry.get("published_parsed") or entry.get("updated_parsed")

    if all(stamp(e) for e in entries):
        entries.sort(key=lambda e: tuple(stamp(e)[:6]), reverse=True)  # newest first, stable

    items: list[Item] = []
    seen: set[str] = set()
    for entry in entries:
        url = (entry.get("link") or "").strip()
        title = clean_text(entry.get("title"))
        if not title or not _valid_url(url) or url in seen:
            continue
        seen.add(url)
        raw = entry.get("summary") or ""
        if not raw and entry.get("content"):
            raw = entry["content"][0].get("value", "")
        when = stamp(entry)
        terms = " ".join(t.get("term", "") for t in entry.get("tags") or [] if isinstance(t, dict))
        items.append(
            Item(
                id=item_id_for(url),
                rank=len(items) + 1,
                title=title,
                url=url,
                summary=clean_text(raw),
                image_url=normalize_image_url(_image_from_entry(entry, raw)),
                published=datetime(*when[:6], tzinfo=UTC) if when else None,
                hashtags=parse_hashtags(terms),
            )
        )
        if len(items) >= limit:
            break
    if not items:
        raise SourceError("feed entries have no usable title/link")
    return items


# ---------------------------------------------------------------- Sheet CSV


def _when(row: dict[str, str], key: str, tz: tzinfo, day_first: bool, end_of_day: bool) -> tuple[datetime | None, str]:
    raw = clean_text(row.get(key))
    if not raw:
        return None, ""
    parsed = parse_when(raw, tz, end_of_day=end_of_day, day_first=day_first)
    if parsed is None and key == "deadline":
        log.warning("sheet: deadline %r is not a date I can read: shown as written, never used to skip", raw)
    return parsed, raw


def parse_sheet_csv(
    text: str, limit: int = 10, tz: tzinfo | None = None, day_first: bool = True
) -> list[Item]:
    tz = tz or resolve_tz("Asia/Kolkata")
    text = text.lstrip("\ufeff")  # byte-order mark some exports add
    head = text[:300].lower()
    if "<html" in head or "<!doctype" in head:
        raise SourceError(
            "the sheet link returned a web page, not CSV: use File -> Share -> Publish to web -> CSV "
            "(or share the sheet as 'Anyone with the link')"
        )
    try:
        reader = csv.DictReader(io.StringIO(text))
        fieldnames = reader.fieldnames
    except csv.Error as exc:
        raise SourceError(f"sheet CSV could not be read: {exc}") from exc
    if not fieldnames:
        raise SourceError("sheet CSV is empty")
    mapping: dict[str, str] = {}
    for original in fieldnames:
        if original is None:
            continue
        norm = re.sub(r"\s+", "_", original.strip().lower())
        mapping[original] = SHEET_ALIASES.get(norm, norm)
    missing = [c for c in SHEET_REQUIRED if c not in mapping.values()]
    if missing:
        raise SourceError(
            f"sheet CSV is missing column(s): {', '.join(missing)} "
            "(see docs/SHEET_TEMPLATE.csv for every column)"
        )

    rows: list[tuple[float, dict[str, str]]] = []
    try:
        for line_no, raw_row in enumerate(reader, start=2):
            row: dict[str, str] = {}
            for key, value in raw_row.items():
                if key not in mapping:
                    continue
                value = (value or "").strip() if isinstance(value, str) else ""
                field = mapping[key]
                if value or field not in row:  # a filled alias column wins over an empty one
                    row[field] = value
            if not row.get("title") and not row.get("url"):
                continue
            number = _NUMBER_RE.search(row.get("rank", ""))
            if not number:
                log.warning("sheet row %d skipped: rank %r is not a number", line_no, row.get("rank"))
                continue
            if not row.get("title") or not _valid_url(row.get("url", "")):
                log.warning("sheet row %d skipped: needs a title and an http(s) url", line_no)
                continue
            rows.append((float(number.group(0)), row))
    except csv.Error as exc:
        raise SourceError(f"sheet CSV is malformed: {exc}") from exc
    if not rows:
        raise SourceError("sheet CSV has no valid rows (need rank, title and an http(s) url)")

    rows.sort(key=lambda pair: pair[0])
    items: list[Item] = []
    seen: set[str] = set()
    for _, row in rows:
        url = row["url"]
        if url in seen:
            continue
        seen.add(url)
        deadline, deadline_text = _when(row, "deadline", tz, day_first, end_of_day=True)
        event_date, event_text = _when(row, "event_date", tz, day_first, end_of_day=False)
        items.append(
            Item(
                id=item_id_for(url),
                rank=len(items) + 1,
                title=clean_text(row["title"]),
                url=url,
                summary=clean_text(row.get("summary")),
                image_url=normalize_image_url(row.get("image_url")),
                video_url=normalize_image_url(row.get("video_url")),
                hashtags=parse_hashtags(row.get("hashtags")),
                deadline=deadline,
                deadline_text=deadline_text,
                event_date=event_date,
                event_text=event_text,
                mode=clean_text(row.get("mode")),
                location=clean_text(row.get("location")),
                team_size=clean_text(row.get("team_size")),
                prize=clean_text(row.get("prize")),
                organizer=clean_text(row.get("organizer")),
            )
        )
        if len(items) >= limit:
            break
    return items


# ---------------------------------------------------------------- loading


def resolve_source(cfg: Config, source_file: str | None = None, dry_run: bool = False) -> tuple[str, str]:
    """Return (kind, location) where kind is rss|sheet_csv and location a URL or local path."""
    if source_file:
        kind = "sheet_csv" if source_file.lower().endswith(".csv") else "rss"
        return kind, source_file
    configured = cfg.get("source.type", "auto")
    sheet = env("SHEET_CSV_URL")
    feed = env("SOURCE_URL")
    if configured == "sheet_csv" or (configured == "auto" and sheet):
        if not sheet:
            raise ConfigError("source.type is sheet_csv but SHEET_CSV_URL is not set")
        return "sheet_csv", normalize_sheet_url(sheet)
    if feed:
        return "rss", feed
    if dry_run:
        sample = cfg.root / "fixtures" / "sample_feed.xml"
        if sample.is_file():
            log.warning("no SHEET_CSV_URL / SOURCE_URL set: dry run uses %s", sample.name)
            return "rss", str(sample)
    raise ConfigError("no source configured: set SHEET_CSV_URL (Google Sheet CSV) or SOURCE_URL (RSS feed)")


def fetch_items(
    cfg: Config,
    session: requests.Session | None = None,
    source_file: str | None = None,
    dry_run: bool = False,
) -> list[Item]:
    kind, location = resolve_source(cfg, source_file, dry_run)
    # read past max_items: events whose registration has closed are dropped later, and the next
    # open ones must still be there to take their place
    limit = max(int(cfg.get("source.max_items", 10)) * 5, 50)
    if re.match(r"^https?://", location):
        session = session or make_session()
        try:
            resp = request_with_retry(
                session,
                "GET",
                location,
                idempotent=True,
                timeout=cfg.get("source.timeout", 20),
                max_attempts=int(cfg.get("http.max_attempts", 3)),
                backoff=float(cfg.get("http.backoff_base", 1.0)),
            )
        except requests.RequestException as exc:
            raise SourceError(redact(f"could not fetch source: {exc}")) from exc
        if resp.status_code != 200:
            hint = " (is the sheet published / shared?)" if resp.status_code in (401, 403, 404) else ""
            raise SourceError(redact(f"source returned HTTP {resp.status_code}{hint}"))
        payload = resp.content
    else:
        path = Path(location)
        if not path.is_absolute():
            path = cfg.root / path
        if not path.is_file():
            raise SourceError(f"source file not found: {path}")
        payload = path.read_bytes()
    try:
        if kind == "sheet_csv":
            day_first = str(cfg.get("source.date_order", "dmy")).lower() != "mdy"
            items = parse_sheet_csv(decode_body(payload), limit, cfg.tz(), day_first)
        else:
            items = parse_rss(payload, limit)
    except SourceError:
        raise
    except Exception as exc:  # any parser surprise becomes a clear source error, never a crash
        raise SourceError(redact(f"source could not be parsed: {exc!r}")) from exc
    log.info(
        "source (%s): %d item(s), %d with a poster; top: %s",
        kind,
        len(items),
        sum(1 for i in items if i.image_url),
        items[0].title if items else "-",
    )
    return items
