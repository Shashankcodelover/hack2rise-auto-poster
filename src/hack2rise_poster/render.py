"""Jinja template rendering (the always-works, no-network path) and final text shaping."""

from __future__ import annotations

import dataclasses
import html
import re
from datetime import UTC, datetime

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .config import Config
from .facts import Facts, build_facts
from .models import Item

PLATFORMS = (
    "discord", "telegram", "linkedin", "instagram", "bluesky", "mastodon", "whatsapp", "youtube", "instagram_reels",
)
SUMMARY_STEPS: tuple[int | None, ...] = (None, 600, 400, 280, 200, 140, 90, 50, 0)
TITLE_STEPS: tuple[int | None, ...] = (None, 120, 80, 50)
# (title limit, facts level) tried in order; for each, the summary shrinks step by step first.
# Facts matter more than the summary, the title more than full facts: level 2 = every fact on its own
# line, 1 = one compact line (deadline · prize · mode), 0 = none.
FIT_PLAN: tuple[tuple[int | None, int], ...] = (
    (None, 2),
    (None, 1),
    (120, 1),
    (80, 1),
    (50, 1),
    (None, 0),
    (80, 0),
    (50, 0),
)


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

    def facts(self, item: Item) -> Facts:
        return build_facts(item, self.now, self.cfg.tz())

    def context(
        self,
        item: Item,
        slot: int,
        summary_limit: int | None,
        title_limit: int | None,
        facts_level: int = 2,
    ) -> dict[str, object]:
        brand = self.cfg.brand
        tags = merge_hashtags(item.hashtags, brand.get("hashtags") or [])
        top_n = int(self.cfg.get("source.top_n", 3))
        local = self.now.astimezone(self.cfg.tz())
        facts = self.facts(item)
        if facts_level >= 2:
            fact_lines = list(facts.lines)
        elif facts_level == 1 and facts.compact():
            fact_lines = [("⏳" if facts.deadline_short else "📌", facts.compact())]
        else:
            fact_lines = []
        # An event (it has a deadline or dates) gets "Register" and the exam-clash call to action;
        # anything else (news, tools, credits) gets "Details" and the brand tagline.
        is_event = bool(facts.deadline or facts.when)
        cta = (brand.get("cta") if is_event else "") or brand.get("tagline") or ""
        return {
            "item": dataclasses.replace(item, title=shorten(item.title, title_limit)),
            "is_event": is_event,
            "link_label": "Register" if is_event else "Details",
            "cta": cta,
            "summary": shorten(item.summary, summary_limit),
            "brand": brand,
            "facts": facts,
            "fact_lines": fact_lines,
            "facts_compact": facts.compact() if facts_level >= 1 else "",
            "urgent": facts.urgent,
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
        facts_level: int = 2,
    ) -> str:
        template = self.env.get_template(f"{platform}.j2")
        return tidy(template.render(**self.context(item, slot, summary_limit, title_limit, facts_level)))

    def render_fitted(self, platform: str, item: Item, limit: int, slot: int = 1) -> str:
        """Render, giving things up in FIT_PLAN order (summary first) until the post fits the limit."""
        text = ""
        for title_limit, facts_level in FIT_PLAN:
            for summary_limit in SUMMARY_STEPS:
                text = self.render(platform, item, slot, summary_limit, title_limit, facts_level)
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
        if platform == "youtube":
            return text.replace("**", "").replace("<", "").replace(">", "")  # YouTube refuses < and >
        if platform != "discord":
            return text.replace("**", "")  # no Markdown on LinkedIn/Instagram/Bluesky/Mastodon
        return text


FORMAT_TAG_RE = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|a|code|pre|span|tg-spoiler|blockquote|br|p)(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)


def merge_hashtags(item_tags: list[str], brand_tags: list[str], limit: int = 2) -> list[str]:
    """The row's first tag(s) then the brand tag, e.g. ['SIH2026', 'Hack2Rise']; no duplicates; max `limit`.

    The brand keeps one slot so every post carries #Hack2Rise; set brand.hashtags: [] to use only row tags.
    """
    merged: list[str] = []
    ordered = [*item_tags[: max(limit - 1, 0)], *brand_tags, *item_tags[max(limit - 1, 0) :]]
    for raw in ordered:
        tag = re.sub(r"[^\w]", "", str(raw).lstrip("#"))
        if tag and tag.lower() not in {t.lower() for t in merged}:
            merged.append(tag)
    return merged[:limit]
