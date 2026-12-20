"""Jinja template rendering (the always-works, no-network path) and final text shaping."""

from __future__ import annotations

import dataclasses
import html
import re
from datetime import UTC, datetime

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .config import Config
from .models import Item

PLATFORMS = ("discord", "telegram", "linkedin", "instagram", "bluesky", "mastodon", "whatsapp")
SUMMARY_STEPS: tuple[int | None, ...] = (None, 600, 400, 280, 200, 140, 90, 50, 0)
TITLE_STEPS: tuple[int | None, ...] = (None, 120, 80, 50)


def shorten(text: str, limit: int | None) -> str:
    """Cut at a sentence end (or word) within limit and add an ellipsis. None = keep all, 0 = drop."""
    if limit is None or len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    window = text[: limit - 1]
    sentence_end = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
    if sentence_end >= limit // 2:
        return window[: sentence_end + 1]
    space = window.rfind(" ")
    cut = window[:space] if space >= limit // 3 else window
    return cut.rstrip(" ,;:-") + "…"


def tidy(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


class Renderer:
    def __init__(self, cfg: Config, now: datetime | None = None):
        self.cfg = cfg
        self.now = now or datetime.now(UTC)
        self.env = Environment(
            loader=FileSystemLoader(str(cfg.root / "memory" / "templates")),
            undefined=StrictUndefined,
            autoescape=False,  # noqa: S701 - plain-text social posts; Telegram escapes with |e
            trim_blocks=True,
            lstrip_blocks=True,
            keep_trailing_newline=False,
        )

    def context(
        self, item: Item, slot: int, summary_limit: int | None, title_limit: int | None
    ) -> dict[str, object]:
        brand = self.cfg.brand
        tags = merge_hashtags(item.hashtags, brand.get("hashtags") or [])
        top_n = int(self.cfg.get("source.top_n", 3))
        local = self.now.astimezone(self.cfg.tz())
        return {
            "item": dataclasses.replace(item, title=shorten(item.title, title_limit)),
            "summary": shorten(item.summary, summary_limit),
            "brand": brand,
            "hashtags": tags,
            "hashtag_line": " ".join(f"#{t}" for t in tags),
            "slot": slot,
            "slot_label": self.cfg.slot_label(slot),
            "date": local.strftime("%d %b %Y"),
            "rank_label": f"Today's #{item.rank} pick" if item.rank <= top_n else "Bonus pick",
        }

    def render(
        self,
        platform: str,
        item: Item,
        slot: int = 1,
        summary_limit: int | None = None,
        title_limit: int | None = None,
    ) -> str:
        template = self.env.get_template(f"{platform}.j2")
        return tidy(template.render(**self.context(item, slot, summary_limit, title_limit)))

    def render_fitted(self, platform: str, item: Item, limit: int, slot: int = 1) -> str:
        """Render, shrinking the summary and then the title until the post fits the limit."""
        text = ""
        for title_limit in TITLE_STEPS:
            for summary_limit in SUMMARY_STEPS:
                text = self.render(platform, item, slot, summary_limit, title_limit)
                if len(text) <= limit:
                    return text
        return text

    @staticmethod
    def finalize(platform: str, text: str, origin: str) -> str:
        """Shape AI text for each platform's formatting rules. Template text is already shaped."""
        text = tidy(text)
        if origin == "template":
            return text
        if platform == "telegram":
            # AI is asked for plain text; strip any stray tags/markdown, then escape for HTML mode.
            text = html.unescape(FORMAT_TAG_RE.sub("", text)).replace("**", "")
            first, _, rest = tidy(text).partition("\n")
            out = f"<b>{html.escape(first, quote=False)}</b>"
            if rest:
                out += "\n" + html.escape(rest, quote=False)
            return out
        if platform == "whatsapp":
            return text.replace("**", "*")  # WhatsApp bold is a single asterisk
        if platform != "discord":
            return text.replace("**", "")  # no Markdown on LinkedIn/Instagram/Bluesky/Mastodon
        return text


FORMAT_TAG_RE = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|a|code|pre|span|tg-spoiler|blockquote|br|p)(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)


def merge_hashtags(item_tags: list[str], brand_tags: list[str], limit: int = 2) -> list[str]:
    """The row's first tag(s) then the brand tag, e.g. ['SIH2026', 'TechPulse']; no duplicates; max `limit`.

    The brand keeps one slot so every post carries #TechPulse; set brand.hashtags: [] to use only row tags.
    """
    merged: list[str] = []
    ordered = [*item_tags[: max(limit - 1, 0)], *brand_tags, *item_tags[max(limit - 1, 0) :]]
    for raw in ordered:
        tag = re.sub(r"[^\w]", "", str(raw).lstrip("#"))
        if tag and tag.lower() not in {t.lower() for t in merged}:
            merged.append(tag)
    return merged[:limit]
