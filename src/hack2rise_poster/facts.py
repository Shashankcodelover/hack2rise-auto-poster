"""Event facts: reading dates, modes and team sizes from the sheet, and wording them for posts.

Everything here is forgiving: a value that cannot be understood is shown as written (or left out),
never an error, so one odd cell can never stop a post.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, time, tzinfo

from .models import Item

MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}
_TIME_RE = re.compile(r"(\d{1,2})(?:[:.](\d{2}))?(?:[:.]\d{2})?\s*([ap]\.?m\.?)?\s*$", re.IGNORECASE)
_DAY_WORDS = re.compile(r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\b,?", re.IGNORECASE)
_ORDINAL = re.compile(r"(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
_TZ_WORDS = re.compile(r"\b(?:ist|utc|gmt|hrs|hours)\b\.?", re.IGNORECASE)
# "9-10 Jan 2027", "Jan 9-10", "9 to 11 Jan", "9 & 10 Jan": several days, so show the text as written
_DAY_RANGE = re.compile(
    r"\b\d{1,2}(?:st|nd|rd|th)?\s*(?:-|–|to|&|and)\s*\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]"
    r"|[A-Za-z]{3,}\.?\s+\d{1,2}(?:st|nd|rd|th)?\s*(?:-|–|to|&|and)\s*\d{1,2}\b"
    r"|\d\s*(?:–|\bto\b)\s*\d",
    re.IGNORECASE,
)
MAX_FACT_CHARS = 90


def _year(value: int) -> int:
    return value + 2000 if value < 100 else value


def _split_time(text: str) -> tuple[str, time | None]:
    """'20 Dec 2026, 6:30 PM' -> ('20 Dec 2026', 18:30). Only a trailing time with ':' or am/pm counts."""
    parts = re.split(r"\s*(?:,|\bat\b|\s)\s*(?=\d{1,2}(?:[:.]\d{2}|\s*[ap]\.?m))", text, maxsplit=1, flags=re.I)
    if len(parts) != 2:
        return text, None
    match = _TIME_RE.match(parts[1].strip())
    if not match:
        return text, None
    hour, minute, ampm = int(match.group(1)), int(match.group(2) or 0), (match.group(3) or "").lower()
    if not ampm and match.group(2) is None:
        return text, None  # a bare number is not a time
    if ampm.startswith("p") and hour < 12:
        hour += 12
    if ampm.startswith("a") and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return text, None
    return parts[0].strip(), time(hour, minute)


# a leading time needs am/pm or a colon: "20.12.26" is a date, not 20:12
_LEAD_TIME = re.compile(r"^\s*(\d{1,2}(?:[:.]\d{2})?\s*[ap]\.?m\.?|\d{1,2}:\d{2})\s*(?:,|\bon\b)?\s*", re.I)


def _split_lead_time(text: str) -> tuple[str, time | None]:
    """'11:59 PM, 20 Dec 2026' -> ('20 Dec 2026', 23:59)."""
    match = _LEAD_TIME.match(text)
    if not match or not re.search(r"[A-Za-z/\-.]\s*\d|\d\s*[A-Za-z/\-.]", text[match.end():]):
        return text, None
    rest, clock = _split_time("1 Jan 2000 " + match.group(1).strip())
    return (text[match.end():], clock) if clock is not None else (text, None)


def _date_parts(text: str, day_first: bool) -> tuple[int, int, int] | None:
    text = text.strip().strip(",")
    match = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if match:
        return int(match.group(1)), int(match.group(2)), int(match.group(3))
    match = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", text)
    if match:
        first, second, year = int(match.group(1)), int(match.group(2)), _year(int(match.group(3)))
        if first > 12 >= second:
            day, month = first, second
        elif second > 12 >= first:
            day, month = second, first
        else:
            day, month = (first, second) if day_first else (second, first)
        return year, month, day
    words = re.findall(r"[A-Za-z]+|\d+", text)
    month = next((MONTHS[w.lower()] for w in words if w.lower() in MONTHS), None)
    numbers = [int(w) for w in words if w.isdigit()]
    if month is None or not numbers:
        return None
    years = [n for n in numbers if n >= 1000]
    days = [n for n in numbers if n < 1000]
    if not years and len(days) == 2 and days[1] > 31:
        years, days = [_year(days[1])], days[:1]  # "Dec 20 26"
    if len(years) != 1 or len(days) != 1:
        return None  # no year ("20 Dec") or several candidate days: too risky to guess
    return years[0], month, days[0]


def parse_when(value: str | None, tz: tzinfo, *, end_of_day: bool = False, day_first: bool = True) -> datetime | None:
    """Read a sheet date/time in the owner's time zone. Returns an aware datetime, or None.

    Accepts ISO 8601 (with or without offset), 2026-12-20, 20/12/2026 (day first by default; 12/20/2026
    is recognised because 20 cannot be a month), 20 Dec 2026, Dec 20, 2026, with an optional time such
    as 18:00 or 6:30 PM. A date without a time means the end of that day for deadlines.
    """
    text = (value or "").strip()
    if not text:
        return None
    try:
        iso = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        iso = None
    if iso is not None:
        if iso.tzinfo is None:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                iso = datetime.combine(iso.date(), time(23, 59) if end_of_day else time(0, 0))
            iso = iso.replace(tzinfo=tz)
        return iso.astimezone(tz)  # so its day and month are the ones the post shows
    cleaned = _TZ_WORDS.sub("", _ORDINAL.sub(r"\1", _DAY_WORDS.sub("", text))).strip(" ,")
    cleaned, lead_clock = _split_lead_time(cleaned)
    date_text, clock = _split_time(cleaned)
    if lead_clock is not None:
        if clock is not None:
            return None  # two times: not a single moment
        clock = lead_clock
    parts = _date_parts(date_text, day_first)
    if parts is None:
        return None
    year, month, day = parts
    try:
        base = datetime(year, month, day)
    except ValueError:
        return None
    if clock is None:
        clock = time(23, 59) if end_of_day else time(0, 0)
    return datetime.combine(base.date(), clock, tzinfo=tz)


def normalize_mode(value: str | None) -> str:
    text = " ".join((value or "").split())
    lowered = text.lower()
    if not lowered:
        return ""
    if "hybrid" in lowered or ("online" in lowered and ("offline" in lowered or "person" in lowered)):
        return "Hybrid"
    if any(word in lowered for word in ("online", "virtual", "remote")):
        return "Online"
    if any(word in lowered for word in ("offline", "in-person", "in person", "on-site", "onsite", "physical")):
        return "Offline"
    return text[:40]


def normalize_team(value: str | None) -> str:
    """'1 - 4 members' -> '1-4 members', '4' -> 'up to 4 members', 'Solo' stays 'Solo'."""
    text = " ".join((value or "").split())
    if not text:
        return ""
    match = re.fullmatch(r"(\d+)\s*(?:-|–|to)\s*(\d+)(?:\s*(?:members?|people|per team))?", text, re.IGNORECASE)
    if match:
        low, high = int(match.group(1)), int(match.group(2))
        return f"{low}–{high} members" if low != high else f"{low} members"
    if re.fullmatch(r"\d+", text):
        number = int(text)
        return "Solo" if number == 1 else f"up to {number} members"
    return text[:40]


def clip(value: str | None, limit: int = MAX_FACT_CHARS) -> str:
    text = " ".join((value or "").replace("|", "·").split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip(" ,;:-·+") + "…"


def is_closed(item: Item, now: datetime) -> bool:
    """Registration has closed or, when no deadline could be read, the (single-day) event is over."""
    if item.deadline is not None:
        return item.deadline < now
    if item.event_date is None or _DAY_RANGE.search(item.event_text):
        return False
    return item.event_date.date() < now.astimezone(item.event_date.tzinfo).date()


def open_items(items: list[Item], now: datetime) -> tuple[list[Item], list[Item]]:
    """Drop events that are closed or over and renumber the rest 1..n (sheet order kept)."""
    open_, closed = [], []
    for item in items:
        (closed if is_closed(item, now) else open_).append(item)
    return [replace(item, rank=index) for index, item in enumerate(open_, start=1)], closed


def _clock(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    suffix = "AM" if moment.hour < 12 else "PM"
    return f"{hour}:{moment.minute:02d} {suffix}"


def _day(moment: datetime, now: datetime) -> str:
    text = f"{moment.strftime('%a')}, {moment.day} {moment.strftime('%b')}"
    return text if moment.year == now.year else f"{text} {moment.year}"


def countdown(deadline: datetime, now: datetime) -> str:
    """'closes today', 'closes tomorrow', 'closes in 5 days'; counted in calendar days of the owner's zone."""
    days = (deadline.date() - now.date()).days
    if days <= 0:
        hours = int((deadline - now).total_seconds() // 3600)
        return "closes today" if hours >= 1 else "closes in under an hour"
    if days == 1:
        return "closes tomorrow"
    return f"closes in {days} days"


@dataclass
class Facts:
    """Event facts worded for posts. Each list is ordered most important first."""

    deadline: str = ""  # "Sun, 20 Dec, 11:59 PM IST (closes in 7 days)"
    deadline_short: str = ""  # "Closes Sun, 20 Dec"
    urgent: bool = False  # closes within 3 days
    prize: str = ""
    where: str = ""  # "Offline · Bengaluru" / "Online"
    team: str = ""
    organizer: str = ""
    when: str = ""  # event dates
    lines: list[tuple[str, str]] = field(default_factory=list)  # (emoji, text), full detail

    @property
    def any(self) -> bool:
        return bool(self.lines)

    def compact(self) -> str:
        """One line for tight platforms: deadline · prize · mode."""
        bits = [self.deadline_short, self.prize and f"Prize: {clip(self.prize, 40)}", self.where]
        return " · ".join(b for b in bits if b)


def build_facts(item: Item, now: datetime, tz: tzinfo) -> Facts:
    facts = Facts()
    now_local = now.astimezone(tz)
    if item.deadline is not None:
        local = item.deadline.astimezone(tz)
        zone = local.tzname() or ""
        stamp = f"{_day(local, now_local)}, {_clock(local)} {zone}".strip()
        days_left = (local.date() - now_local.date()).days
        facts.urgent = 0 <= days_left <= 3
        facts.deadline = f"{stamp} ({countdown(local, now_local)})" if days_left >= 0 else stamp
        if days_left == 0:
            facts.deadline_short = "Closes today"
        elif days_left == 1:
            facts.deadline_short = "Closes tomorrow"
        else:
            facts.deadline_short = f"Closes {_day(local, now_local)}"
    elif item.deadline_text:
        facts.deadline = clip(item.deadline_text, 60)
        facts.deadline_short = f"Closes {clip(item.deadline_text, 30)}"
    if item.event_date is not None and not _DAY_RANGE.search(item.event_text):
        facts.when = _day(item.event_date.astimezone(tz), now_local)
    elif item.event_text:
        facts.when = clip(item.event_text, 60)
    facts.prize = clip(item.prize)
    mode = normalize_mode(item.mode)
    location = clip(item.location, 50)
    if mode == "Online":
        facts.where = "Online" + (f" · {location}" if location and "online" not in location.lower() else "")
    else:
        facts.where = " · ".join(b for b in (mode, location) if b)
    facts.team = normalize_team(item.team_size)
    facts.organizer = clip(item.organizer, 60)
    rows = [
        ("⏳", facts.deadline and f"Registration closes: {facts.deadline}"),
        ("📅", facts.when and f"Event: {facts.when}"),
        ("🏆", facts.prize and f"Prizes: {facts.prize}"),
        ("📍", facts.where),
        ("👥", facts.team and f"Team: {facts.team}"),
        ("🏢", facts.organizer and f"By: {facts.organizer}"),
    ]
    facts.lines = [(emoji, text) for emoji, text in rows if text]
    return facts

