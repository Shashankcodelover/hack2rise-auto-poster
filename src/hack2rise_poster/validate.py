"""Post validation: length, links, banned phrases, hashtags, leftover placeholders."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .config import Config
from .facts import MONTHS
from .models import Item

URL_RE = re.compile(r"https?://[^\s<>\"']+")
TRAILING = ".,;:!?)]}*_~'\""
HASHTAG_RE = re.compile(r"(?<![\w&/])#([A-Za-z_]\w*)")
TAG_RE = re.compile(r"<[^>]+>")

FORMAT_NOTES = {
    "discord": "Discord Markdown allowed (**bold**). No hashtags. Put the item URL on its own line.",
    "telegram": (
        "Plain text only: no HTML tags and no Markdown symbols. The first line becomes the bold headline "
        "automatically. No hashtags. Put the item URL on its own line. If the limit is 1024 it is a photo "
        "caption: keep it tight."
    ),
    "linkedin": (
        "Warm, professional, short paragraphs. End with one question that invites comments. "
        "No Markdown. At most 2 hashtags, at the very end."
    ),
    "instagram": (
        "Caption for an image post. Links are not clickable: do NOT include any URL; say 'link in bio'. "
        "At most 2 hashtags, at the very end."
    ),
    "bluesky": "Very short and punchy. Must include the item URL. No Markdown. At most 2 hashtags.",
    "mastodon": "Short plain text. Include the item URL. At most 2 hashtags, at the end.",
    "whatsapp": "WhatsApp formatting only: *bold* and _italic_. Include the item URL. No hashtags.",
    "youtube": (
        "Description of a YouTube Short (a 15-second vertical video about this item). First line: a hook with "
        "the most useful fact (the deadline or the prize). Plain text, no Markdown, never the characters < or >. "
        "Put the item URL on its own line. End with at most 3 hashtags; #Shorts is added automatically."
    ),
    "instagram_reels": (
        "Caption for an Instagram Reel (a 15-second vertical video about this item). Links are not clickable: "
        "do NOT include any URL; say 'link in bio'. At most 2 hashtags, at the very end."
    ),
}


# Amounts: ₹1,00,000 / Rs. 50,000 / INR 5000 / $300 / USD 1k / 2 lakh / ₹1.5 crore / 10K
_MULTIPLIERS = {"k": 1e3, "thousand": 1e3, "l": 1e5, "lac": 1e5, "lakh": 1e5, "lakhs": 1e5, "lacs": 1e5,
                "cr": 1e7, "crore": 1e7, "crores": 1e7, "m": 1e6, "mn": 1e6, "million": 1e6}
_NUMBER = r"(\d[\d,]*(?:\.\d+)?)"
_SCALE = r"(?:\s?(k|thousand|lakhs?|lacs?|l|crores?|cr|million|mn|m)\b)?"
_MONEY_RE = re.compile(
    r"(?:₹|rs\.?|inr|\$|usd|€|eur|£)\s?" + _NUMBER + _SCALE + r"|" + _NUMBER + r"\s?(lakhs?|lacs?|crores?)\b",
    re.IGNORECASE,
)
_ANY_NUMBER_RE = re.compile(_NUMBER + _SCALE, re.IGNORECASE)
_MONTH_NAMES = "|".join(sorted(MONTHS, key=len, reverse=True))
_DAY_MONTH_RE = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_NAMES})\b\.?", re.IGNORECASE)
_ORD = r"(?:st|nd|rd|th)?"
_RANGE_RE = re.compile(
    rf"\b(\d{{1,2}}){_ORD}\s*(?:-|–|to|&|and)\s*\d{{1,2}}{_ORD}\s+({_MONTH_NAMES})\b", re.IGNORECASE
)
_MONTH_DAY_RE = re.compile(rf"\b({_MONTH_NAMES})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.IGNORECASE)


def _value(number: str, scale: str | None) -> float:
    return float(number.replace(",", "")) * _MULTIPLIERS.get((scale or "").lower(), 1.0)


def _source_text(item: Item) -> str:
    return " ".join(
        str(v)
        for v in (item.title, item.summary, item.prize, item.deadline_text, item.event_text, item.team_size,
                  item.location, item.organizer)
        if v
    )


def _day_months(text: str) -> set[tuple[int, int]]:
    pairs = {(int(d), MONTHS[m.lower()]) for d, m in _DAY_MONTH_RE.findall(text)}
    pairs |= {(int(d), MONTHS[m.lower()]) for m, d in _MONTH_DAY_RE.findall(text)}
    pairs |= {(int(d), MONTHS[m.lower()]) for d, m in _RANGE_RE.findall(text)}  # "9-10 Jan": the 9th too
    return pairs


def invented_facts(text: str, item: Item) -> list[str]:
    """Amounts and dates in AI text that the item does not contain. Templates never need this.

    Students act on these numbers, so a prize or deadline the model made up is worse than no AI at all.
    """
    source = _source_text(item)
    problems: list[str] = []
    known = set()
    for match in _ANY_NUMBER_RE.finditer(source):
        known.add(_value(match.group(1), None))
        known.add(_value(match.group(1), match.group(2)))
    for match in _MONEY_RE.finditer(text):
        number, scale = (match.group(1), match.group(2)) if match.group(1) else (match.group(3), match.group(4))
        if _value(number, scale) not in known:  # the scale counts: "teams of 6" does not allow "₹6 lakh"
            amount = match.group(0).strip()
            problems.append(f"mentions an amount ({amount}) that is not in the item: copy amounts exactly")
    allowed = _day_months(source)
    for moment in (item.deadline, item.event_date):
        if moment is not None:
            allowed.add((moment.day, moment.month))
    for day, month in sorted(_day_months(text) - allowed):
        name = next(k for k, v in MONTHS.items() if v == month).title()
        problems.append(f"mentions a date ({day} {name}) that is not in the item: copy dates exactly")
    return problems


@dataclass
class PlatformSpec:
    platform: str
    limit: int
    require_url: bool
    max_hashtags: int | None
    notes: str


def spec_for(cfg: Config, platform: str, limit: int | None = None) -> PlatformSpec:
    settings = cfg.platform(platform)
    max_tags = settings.get("max_hashtags")
    return PlatformSpec(
        platform=platform,
        limit=int(limit if limit is not None else settings.get("max_chars", 1000)),
        require_url=bool(settings.get("require_url", True)),
        max_hashtags=int(max_tags) if max_tags is not None else None,
        notes=FORMAT_NOTES.get(platform, ""),
    )


def parse_banned_phrases(style_guide: str) -> list[str]:
    """Bullet items under a '## Banned phrases' heading in memory/style_guide.md."""
    phrases: list[str] = []
    in_section = False
    for line in style_guide.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            in_section = "banned" in stripped.lower()
            continue
        if in_section and stripped.startswith(("- ", "* ")):
            phrase = stripped[2:].strip().strip('"').strip("'").strip()
            if phrase:
                phrases.append(phrase)
    return phrases


def extract_urls(text: str) -> list[str]:
    return [u.rstrip(TRAILING) for u in URL_RE.findall(text)]


def same_url(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


def plain_text(platform: str, text: str) -> str:
    if platform == "telegram":
        return html.unescape(TAG_RE.sub("", text))
    return text


def count_hashtags(text: str) -> int:
    return len(HASHTAG_RE.findall(URL_RE.sub(" ", text)))


def validate_post(
    platform: str,
    text: str,
    item: Item,
    spec: PlatformSpec,
    banned: Sequence[str] = (),
    allowed_urls: Iterable[str] = (),
    check_voice: bool = True,
) -> list[str]:
    """Return a list of human-readable problems; empty means the post is valid.

    check_voice=False (template posts) skips banned phrases and hashtag counts, because those
    would only come from the quoted source text, which must not block a post.
    """
    plain = plain_text(platform, text)
    if not plain.strip():
        return ["post is empty"]
    problems: list[str] = []
    if len(text) > spec.limit:
        problems.append(f"too long: {len(text)} characters, limit is {spec.limit}")
    if "{{" in text or "}}" in text or "{%" in text:
        problems.append("contains a leftover template placeholder")
    urls = extract_urls(plain)
    allowed = [a for a in allowed_urls if a]
    hits = sum(1 for u in urls if same_url(u, item.url))
    if spec.require_url and hits == 0:
        problems.append(f"missing the item URL {item.url}")
    if hits > 1:
        problems.append(f"the item URL appears {hits} times; it must appear exactly once")
    extra = [u for u in urls if not same_url(u, item.url) and not any(same_url(u, a) for a in allowed)]
    if extra:
        problems.append("contains URL(s) other than the item URL: " + ", ".join(sorted(set(extra))))
    if not check_voice:
        return problems
    problems.extend(invented_facts(plain, item))
    lowered = plain.lower()
    for phrase in banned:
        if phrase.lower() in lowered:
            problems.append(f"uses banned phrase: {phrase!r}")
    if spec.max_hashtags is not None:
        tags = count_hashtags(plain)
        if tags > spec.max_hashtags:
            problems.append(f"has {tags} hashtags; at most {spec.max_hashtags} allowed")
    return problems
