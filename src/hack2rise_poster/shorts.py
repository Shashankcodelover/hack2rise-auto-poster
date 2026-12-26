"""YouTube Shorts metadata: title, tags and a description YouTube accepts.

Titles and tags are built from the item's checked facts only (no AI), so they can never carry an invented
prize or date. The description is the platform text (AI or template), cleaned for YouTube's rules.
"""

from __future__ import annotations

import re

from .facts import Facts, clip
from .models import Item

TITLE_MAX = 100  # characters (YouTube's limit)
TAGS_MAX = 500  # characters, counted YouTube's way (see tags_length)
DESCRIPTION_MAX_BYTES = 5000  # YouTube counts the description in UTF-8 bytes
_FORBIDDEN = str.maketrans({"<": "", ">": ""})  # YouTube rejects titles/descriptions containing < or >
_SPACES = re.compile(r"\s+")


def clean_title(text: str) -> str:
    return _SPACES.sub(" ", (text or "").translate(_FORBIDDEN)).strip()


def youtube_title(item: Item, facts: Facts) -> str:
    """'<event> | Closes Sun, 20 Dec | Prize ₹1,00,000', keeping as many facts as fit in 100 characters."""
    title = clean_title(item.title) or "Hackathon pick"
    extras = [clean_title(facts.deadline_short)]
    if facts.prize:
        extras.append(clean_title(f"Prize {clip(facts.prize, 34)}"))
    if title and len(title) > TITLE_MAX:
        cut = title[: TITLE_MAX - 1]
        space = cut.rfind(" ")
        return (cut[:space] if space > TITLE_MAX // 2 else cut).rstrip(" ,:;-|") + "…"
    for extra in extras:
        if extra and len(f"{title} | {extra}") <= TITLE_MAX:
            title = f"{title} | {extra}"
    return title


def _tag(text: str, limit: int = 60) -> str:
    text = _SPACES.sub(" ", clean_title(text).replace(",", " ").replace('"', "")).strip(" #")
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return (cut[: cut.rfind(" ")] if " " in cut else cut).rstrip(" :;-|")


def tags_length(tags: list[str]) -> int:
    """YouTube's count: each tag's characters, +2 for the quotes around a tag with a space, +1 per comma."""
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + max(0, len(tags) - 1)


def youtube_tags(item: Item, facts: Facts, brand_name: str, limit: int = TAGS_MAX - 20) -> list[str]:
    """Search terms students type, most specific first; no duplicates; within YouTube's 500-character limit."""
    mode = (item.mode or "").strip().lower()
    city = (item.location or "").strip()
    if facts.deadline or facts.when:  # an event
        topical = [
            "hackathon",
            "hackathon india",
            f"{mode} hackathon" if mode in ("online", "offline", "hybrid") else "",
            f"hackathon {city}" if city else "",
            item.organizer,
            "student hackathon",
            "hackathons for students",
            "college hackathon",
            "coding competition",
            f"hackathon {item.event_date.year}" if item.event_date else "",
        ]
    else:  # news, tools, credits
        topical = [item.organizer, "students", "student resources", "tech for students", "coding"]
    candidates = [brand_name, *item.hashtags, item.title, *topical, "engineering students", "tech events india"]
    tags: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        tag = _tag(str(raw or ""))
        if not tag or tag.lower() in seen:
            continue
        if tags_length([*tags, tag]) > limit:
            continue
        tags.append(tag)
        seen.add(tag.lower())
    return tags


def youtube_description(text: str) -> str:
    """No < or >, #Shorts present (YouTube also detects Shorts by shape and length), at most 5000 bytes."""
    text = (text or "").translate(_FORBIDDEN).strip()
    if "#shorts" not in text.lower():
        lines = text.rstrip().split("\n")
        if lines and lines[-1].lstrip().startswith("#"):
            lines[-1] = lines[-1].rstrip() + " #Shorts"
            text = "\n".join(lines)
        else:
            text = f"{text}\n\n#Shorts" if text else "#Shorts"
    data = text.encode("utf-8")
    if len(data) <= DESCRIPTION_MAX_BYTES:
        return text
    return data[: DESCRIPTION_MAX_BYTES - 3].decode("utf-8", errors="ignore").rstrip() + "…"
