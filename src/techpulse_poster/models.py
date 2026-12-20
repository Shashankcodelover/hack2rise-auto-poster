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
    published: datetime | None = None
    hashtags: list[str] = field(default_factory=list)  # per-item tags (sheet column hashtags)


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


@dataclass
class Result:
    platform: str
    status: Status
    post_id: str | None = None
    error: str | None = None
