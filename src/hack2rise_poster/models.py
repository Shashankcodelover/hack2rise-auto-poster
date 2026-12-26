"""Data contracts shared by sources, renderers and publishers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

Status = Literal["ok", "skipped", "failed", "dry_run"]


def item_id_for(url: str) -> str:
    return hashlib.sha1(url.strip().encode("utf-8"), usedforsecurity=False).hexdigest()


@dataclass
class Item:
    """Normalized source item."""

    id: str
    rank: int
    title: str
    url: str
    summary: str
    image_url: str | None = None  # the poster for this item (sheet column image_url / poster)
    video_url: str | None = None  # the team's own clip for Shorts/Reels (sheet column video_url)
    published: datetime | None = None
    hashtags: list[str] = field(default_factory=list)  # per-item tags (sheet column hashtags)
    # Event facts (optional sheet columns). Unparseable dates keep their text in *_text.
    deadline: datetime | None = None  # registration closes (aware); closed events are never posted
    deadline_text: str = ""
    event_date: datetime | None = None
    event_text: str = ""
    mode: str = ""  # Online / Offline / Hybrid
    location: str = ""
    team_size: str = ""
    prize: str = ""
    organizer: str = ""


@dataclass
class Post:
    """One rendered post for one platform."""

    platform: str
    text: str
    image_path: str | None = None
    source_item_id: str = ""
    image_url: str | None = None
    origin: str = "template"
    problems: list[str] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)
    video_path: str | None = None  # the short for YouTube Shorts / Instagram Reels
    video_title: str = ""  # YouTube title
    video_tags: list[str] = field(default_factory=list)  # YouTube tags
    cover_ms: int = 0  # Reels cover frame


@dataclass
class Result:
    platform: str
    status: Status
    post_id: str | None = None
    error: str | None = None
