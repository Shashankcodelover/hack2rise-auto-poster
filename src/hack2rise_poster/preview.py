"""Preview: one HTML page with every post for each of today's slots, on every platform. Posts nothing.

Uses exactly the code a live run uses (same source, same closed-event filter, same templates, same
validation, same card, same video), so what the page shows is what would go out. Needs no keys: without
--ai (or without GEMINI_API_KEY) the template text is shown, which is also what a run without AI posts.
When a video platform is on (or with --video) each slot's Shorts/Reels video is made and shown too.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import requests

from .adapters import Adapter
from .adapters.base import make_session
from .ai import AIWriter
from .card import make_card
from .config import Config, install_redaction, redact
from .facts import build_facts, open_items
from .models import Item, Post
from .render import Renderer
from .runner import attach_video, build_adapters, build_posts, load_style_guide
from .state import State
from .validate import parse_banned_phrases

log = logging.getLogger("hack2rise_poster")


class _TemplatesOnly:
    """Stands in for the AI writer when the preview should show template text."""

    def generate(self, *args, **kwargs):
        return None


@dataclass
class SlotPreview:
    slot: int
    item: Item | None
    posts: dict[str, Post] = field(default_factory=dict)
    card: str | None = None  # file name inside the preview folder
    limits: dict[str, int] = field(default_factory=dict)
    posted: list[str] = field(default_factory=list)
    video: str | None = None  # file name inside the preview folder
    video_note: str = ""


def _platforms(cfg: Config, session: requests.Session) -> list[Adapter]:
    templates = cfg.root / "memory" / "templates"
    return [a for a in build_adapters(cfg, session, dry_run=True) if (templates / f"{a.name}.j2").is_file()]


def build_preview(
    cfg: Config,
    out_dir: Path | None = None,
    *,
    source_file: str | None = None,
    use_ai: bool = False,
    session: requests.Session | None = None,
    now: datetime | None = None,
    videos: bool | None = None,
) -> Path:
    """Write <out_dir>/index.html (+ cards/, videos/) and return the path of index.html.

    videos=None makes the videos when a video platform (youtube, instagram_reels) is enabled in config.yaml.
    """
    install_redaction()
    session = session or make_session()
    now = now or datetime.now(UTC)
    out_dir = Path(out_dir) if out_dir else cfg.root / "preview"
    (out_dir / "cards").mkdir(parents=True, exist_ok=True)
    from .sources import fetch_items  # local: keeps this module importable in tests without network

    items = fetch_items(cfg, session, source_file, dry_run=True)
    items, closed = open_items(items, now)
    top_n = int(cfg.get("source.top_n", 3))
    adapters = _platforms(cfg, session)
    style = load_style_guide(cfg)
    banned = parse_banned_phrases(style)
    writer = AIWriter(cfg, style, session, now) if use_ai else _TemplatesOnly()
    state = State(cfg.root)
    with_poster_default = bool(cfg.get("poster.enabled", True))
    if videos is None:
        videos = any(a.needs_video and a.flag() for a in adapters)

    slots: list[SlotPreview] = []
    for slot in range(1, top_n + 1):
        item = items[slot - 1] if len(items) >= slot else None
        preview = SlotPreview(slot, item)
        if item is not None:
            with_poster = with_poster_default and bool(item.image_url)
            preview.limits = {a.name: a.text_limit(with_poster) for a in adapters}
            preview.posts = build_posts(
                cfg, item, slot, adapters, Renderer(cfg, now), writer, banned, with_poster  # type: ignore[arg-type]
            )
            for adapter in adapters:  # YouTube title, tags and #Shorts, exactly as a live run sets them
                if adapter.needs_video and adapter.name in preview.posts:
                    attach_video(cfg, adapter, preview.posts[adapter.name], item, None, "", True, now)
            preview.posted = [a.name for a in adapters if state.is_posted(item.id, a.name)]
            if videos:
                preview.video, preview.video_note = _make_video(cfg, item, slot, out_dir, session, now)
            try:  # always drawn: shown when there is no poster, and when the poster link fails to load
                preview.card = make_card(item, cfg, out_dir / "cards", now=now).name
            except Exception as exc:  # the page still shows the text
                log.warning("card for slot %d not drawn: %s", slot, redact(exc))
        slots.append(preview)

    page = out_dir / "index.html"
    page.write_text(render_page(cfg, slots, closed, adapters, now, use_ai), encoding="utf-8")
    log.info("preview written: %s", page)
    return page


def _make_video(
    cfg: Config, item: Item, slot: int, out_dir: Path, session: requests.Session, now: datetime
) -> tuple[str | None, str]:
    from .video import VideoError, make_video, poster_for_video

    path = out_dir / "videos" / f"slot{slot}.mp4"
    try:
        video = make_video(item, cfg, path, poster=poster_for_video(item, cfg, session), session=session, now=now)
    except VideoError as exc:
        log.warning("video for slot %d not made: %s", slot, exc)
        return None, f"The video could not be made: {redact(exc)}"
    source = "the row's own clip, improved" if video.source == "clip" else "generated from the event facts"
    return f"videos/{path.name}", f"{video.seconds:.0f} s, {video.size_bytes // 1024} KB, {source}"


# ---------------------------------------------------------------- html

_CSS = """
:root{--bg:#15123A;--card:#211C52;--line:#3B3478;--text:#F4F2FF;--soft:#B9B3E6;--accent:#FF7A1A;--pop:#FF3D7F;
--ok:#3DDC97;--warn:#FFC145}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
background:linear-gradient(135deg,#15123A,#2B1870);color:var(--text);min-height:100vh}
main{max-width:1180px;margin:0 auto;padding:32px 20px 64px}h1{font-size:30px;margin:0 0 4px}
h2{font-size:22px;margin:40px 0 12px}.sub{color:var(--soft);margin:0 0 20px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}.chip{border:1px solid var(--line);border-radius:999px;
padding:4px 12px;font-size:13px;color:var(--soft)}.chip b{color:var(--text)}.on{border-color:var(--ok)}
.slot{background:rgba(255,255,255,.04);border:1px solid var(--line);border-radius:20px;padding:20px;margin:16px 0}
.head{display:flex;gap:20px;align-items:flex-start}.head img{width:260px;border-radius:14px;flex:none}
.badge{display:inline-block;background:var(--accent);color:#15123A;font-weight:700;border-radius:999px;
padding:2px 12px;font-size:13px}.badge.pop{background:var(--pop)}.title{font-size:22px;font-weight:800;margin:8px 0}
.facts{color:var(--soft);font-size:14px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));
gap:14px;margin-top:18px}.post{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px}
.post h3{margin:0 0 8px;font-size:15px;display:flex;justify-content:space-between;gap:8px}
.meta{font-weight:400;color:var(--soft);font-size:12px}pre{white-space:pre-wrap;word-wrap:break-word;margin:0;
font:14px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--text)}
.video{display:flex;gap:18px;align-items:flex-start;margin-top:16px}.video video{width:220px;border-radius:14px;
flex:none;background:#000}.bad{border-color:var(--pop)}.problem{color:var(--pop);font-size:13px;margin-top:8px}.note{color:var(--warn)}
a{color:var(--accent)}ul{color:var(--soft)}
@media(max-width:700px){.head{flex-direction:column}.head img{width:100%}}
"""


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def render_page(
    cfg: Config,
    slots: list[SlotPreview],
    closed: list[Item],
    adapters: list[Adapter],
    now: datetime,
    use_ai: bool,
) -> str:
    tz = cfg.tz()
    local = now.astimezone(tz)
    chips = []
    for a in adapters:
        enabled, missing = a.flag(), a.missing_secrets()
        state = "posts" if enabled and not missing else ("on, keys missing" if enabled else "off in config.yaml")
        live = " on" if enabled and not missing else ""
        chips.append(f'<span class="chip{live}"><b>{_e(a.name)}</b> · {state}</span>')
    name = cfg.brand.get("name") or "Hack2Rise"
    text_from = "AI (Gemini) where it passed every check, templates elsewhere" if use_ai else "templates (no AI call)"
    parts = [
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        f"<title>{_e(name)} post preview</title><style>{_CSS}</style></head><body><main>",
        f"<h1>{_e(name)} · post preview</h1>",
        f"<p class=\"sub\">{_e(local.strftime('%A %d %b %Y, %H:%M'))} ({_e(cfg.get('timezone', 'IST'))}) · "
        f"text from {_e(text_from)} · nothing was posted</p>",
        "<div class=\"chips\">" + "".join(chips) + "</div>",
    ]
    for sp in slots:
        parts.append(f"<h2>Slot {sp.slot} · {_e(cfg.slot_label(sp.slot))}</h2>")
        if sp.item is None:
            parts.append('<div class="slot"><p class="note">No open item for this slot: '
                         "the run posts nothing.</p></div>")
            continue
        item = sp.item
        facts = build_facts(item, now, tz)
        badge = ""
        if facts.deadline_short:
            badge = f'<span class="badge{" pop" if facts.urgent else ""}">{_e(facts.deadline_short)}</span>'
        fact_line = " · ".join(_e(v) for v in (facts.deadline, facts.when, facts.prize, facts.where, facts.team) if v)
        image = ""
        card_src = f"cards/{sp.card}" if sp.card else ""
        if item.image_url:
            fallback = f' onerror="this.onerror=null;this.src=\'{_e(card_src)}\'"' if card_src else ""
            image = f'<img src="{_e(item.image_url)}" alt="event poster" loading="lazy"{fallback}>'
        elif card_src:
            image = f'<img src="{_e(card_src)}" alt="Instagram card for slot {sp.slot}">'
        posted = ""
        if sp.posted:
            posted = f'<p class="note">Already posted on {_e(", ".join(sp.posted))}: a live run skips those.</p>'
        parts.append(
            f'<div class="slot"><div class="head">{image}<div>{badge}<div class="title">#{item.rank} · '
            f'{_e(item.title)}</div><div class="facts">{fact_line}</div>'
            f'<p><a href="{_e(item.url)}" rel="noopener">{_e(item.url)}</a></p>{posted}'
            f'<p class="facts">Instagram image: {"the event poster" if item.image_url else "the generated card"}'
            "</p></div></div>"
        )
        if sp.video:
            parts.append(
                f'<div class="video"><video src="{_e(sp.video)}" controls playsinline preload="metadata"></video>'
                f'<div><b>Shorts / Reels video</b><p class="facts">{_e(sp.video_note)}</p>'
                "<p class=\"facts\">The same file goes to YouTube Shorts and Instagram Reels.</p></div></div>"
            )
        elif sp.video_note:
            parts.append(f'<p class="note">{_e(sp.video_note)}</p>')
        parts.append('<div class="grid">')
        for name, post in sp.posts.items():
            shown = post.text
            if name == "telegram":  # Telegram renders its HTML: show the text a reader sees
                shown = html.unescape(re.sub(r"</?(?:b|i|u|s|a|code|pre)(?:\s[^>]*)?>", "", shown))
            limit = sp.limits.get(name)
            count = f"{len(post.text)}/{limit}" if limit else str(len(post.text))
            problems = "".join(f"<div class=\"problem\">⚠ {_e(p)}</div>" for p in post.problems)
            if post.video_title:  # YouTube: the title and tags are part of what goes out
                shown = f"TITLE: {post.video_title}\nTAGS: {', '.join(post.video_tags)}\n\n{shown}"
            parts.append(
                f'<div class="post{" bad" if post.problems else ""}"><h3>{_e(name)}'
                f'<span class="meta">{_e(post.origin)} · {count} chars</span></h3>'
                f"<pre>{_e(shown)}</pre>{problems}</div>"
            )
        parts.append("</div></div>")
    if closed:
        parts.append("<h2>Skipped: registration closed</h2><ul>")
        parts += [f"<li>{_e(i.title)}</li>" for i in closed[:20]]
        parts.append("</ul>")
    parts.append("</main></body></html>")
    return "\n".join(parts)
