"""Orchestration: source -> select -> render (AI or templates) -> validate -> publish -> state."""

from __future__ import annotations

import html
import logging
import os
import shutil
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import requests

from .adapters import ADAPTER_CLASSES, Adapter
from .adapters.base import SleepFn, make_session
from .ai import AIWriter
from .card import PosterError, PosterSet, make_instagram_image, prepare_poster
from .config import Config, ConfigError, env, install_redaction, redact
from .facts import build_facts, open_items
from .models import Item, Post, Result
from .notify import Notifier, annotate
from .render import Renderer
from .select import select_per_platform
from .shorts import youtube_description, youtube_tags, youtube_title
from .sources import SourceError, fetch_items
from .state import State
from .validate import PlatformSpec, parse_banned_phrases, spec_for, validate_post
from .video import VideoError, VideoSet, make_video

log = logging.getLogger("hack2rise_poster")

TOKEN_SECRETS = (("linkedin", "LINKEDIN_ACCESS_TOKEN"), ("instagram", "IG_ACCESS_TOKEN"))


def build_adapters(
    cfg: Config, session: requests.Session, dry_run: bool, sleep: SleepFn = time.sleep
) -> list[Adapter]:
    return [cls(cfg, session=session, dry_run=dry_run, sleep=sleep) for cls in ADAPTER_CLASSES]


def parse_platforms(value: str | None) -> set[str] | None:
    if not value or not value.strip():
        return None
    known = {cls.name for cls in ADAPTER_CLASSES}
    chosen = {p.strip().lower() for p in value.split(",") if p.strip()}
    unknown = chosen - known
    if unknown:
        raise ConfigError(f"unknown platform(s): {', '.join(sorted(unknown))} (known: {', '.join(sorted(known))})")
    return chosen


def load_style_guide(cfg: Config) -> str:
    path = cfg.root / "memory" / "style_guide.md"
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError as exc:
        log.warning("style guide unreadable (%s): continuing without it", exc)
        return ""


# ---------------------------------------------------------------- rendering


def build_posts(
    cfg: Config,
    item: Item,
    slot: int,
    adapters: list[Adapter],
    renderer: Renderer,
    writer: AIWriter,
    banned: list[str],
    with_poster: bool = False,
) -> dict[str, Post]:
    """One AI call per item (plus at most one corrective retry); templates fill every gap.

    A template that fails to render (for example after a bad edit) only affects its own platform.
    """
    allowed = [cfg.brand.get("site_url") or ""]
    specs: dict[str, PlatformSpec] = {a.name: spec_for(cfg, a.name, a.text_limit(with_poster)) for a in adapters}
    templates: dict[str, str] = {}
    template_errors: dict[str, str] = {}
    for platform, spec in specs.items():
        try:
            templates[platform] = renderer.render_fitted(platform, item, spec.limit, slot)
        except Exception as exc:  # jinja2 syntax/undefined errors, missing template file
            template_errors[platform] = f"template memory/templates/{platform}.j2 failed: {exc}"
            log.error("%s: %s", platform, template_errors[platform])
    chosen: dict[str, tuple[str, str]] = {}

    first = writer.generate(item, specs, templates)
    if first:
        pending: dict[str, list[str]] = {}
        for platform, spec in specs.items():
            raw = first.texts.get(platform)
            if raw is None:
                pending[platform] = ["missing from your JSON"]
                continue
            text = renderer.finalize(platform, raw, "ai")
            problems = validate_post(platform, text, item, spec, banned, allowed)
            if problems:
                pending[platform] = problems
            else:
                chosen[platform] = (text, f"ai:{first.model}")
        if pending:
            log.info("AI output needs fixes for %s: retrying once", ", ".join(pending))
            retry = writer.generate(
                item, {p: specs[p] for p in pending}, templates, feedback=pending, start_model=first.model
            )
            for platform in pending:
                raw = retry.texts.get(platform) if retry else None
                if raw is None:
                    continue
                text = renderer.finalize(platform, raw, "ai")
                if not validate_post(platform, text, item, specs[platform], banned, allowed):
                    chosen[platform] = (text, f"ai:{retry.model} (retry)")

    posts: dict[str, Post] = {}
    for platform, spec in specs.items():
        if platform in chosen:
            text, origin = chosen[platform]
            problems: list[str] = []
        elif platform in templates:
            text, origin = templates[platform], "template"
            problems = validate_post(platform, text, item, spec, banned, allowed, check_voice=False)
        else:
            text, origin, problems = "", "none", [template_errors[platform]]
        log.info("%s: text from %s (%d chars)", platform, origin, len(text))
        posts[platform] = Post(
            platform=platform,
            text=text,
            source_item_id=item.id,
            origin=origin,
            problems=problems,
            meta={"url": item.url, "title": item.title, "summary": item.summary},
        )
    return posts


def get_poster(cfg: Config, item: Item, session: requests.Session, dry_run: bool, work_dir: Path) -> PosterSet | None:
    """Download and prepare the item's poster once. Any problem means 'post without it', never a failure."""
    if not item.image_url or not cfg.get("poster.enabled", True) or dry_run:
        return None
    try:
        return prepare_poster(item, cfg, session, work_dir)
    except PosterError as exc:
        log.warning("poster not used (%s): posting text only", redact(exc))
    except Exception as exc:  # disk full, Pillow internals: still never block the post
        log.warning("poster not used (unexpected %s): posting text only", redact(repr(exc)))
    return None


def attach_poster(adapter: Adapter, post: Post, item: Item, poster: PosterSet | None, dry_run: bool) -> None:
    if not adapter.wants_poster():
        return
    if poster is not None:
        post.image_path = str(poster.small if adapter.name == "bluesky" else poster.standard)
    elif dry_run and item.image_url and adapter.cfg.get("poster.enabled", True):
        post.image_path = item.image_url  # preview only: shows which poster a live run would attach


# ---------------------------------------------------------------- short video


def get_video(
    cfg: Config,
    item: Item,
    session: requests.Session,
    dry_run: bool,
    work_dir: Path,
    poster: PosterSet | None,
    now: datetime,
) -> tuple[VideoSet | None, str]:
    """Make the item's short once for every video platform. Returns (video, "") or (None, why not)."""
    if dry_run:
        return None, "dry run: the video is not made (run `python -m hack2rise_poster preview` to watch it)"
    try:
        return make_video(item, cfg, work_dir / f"{item.id}.mp4", poster=poster, session=session, now=now,
                          work_dir=work_dir), ""
    except VideoError as exc:
        log.error("video not made: %s", exc)
        return None, redact(exc)
    except Exception as exc:  # last guard: only the video platforms may fail
        log.error("video not made (unexpected %r)", exc)
        return None, redact(f"unexpected error: {exc!r}")


def attach_video(
    cfg: Config,
    adapter: Adapter,
    post: Post,
    item: Item,
    video: VideoSet | None,
    video_error: str,
    dry_run: bool,
    now: datetime,
) -> str | None:
    """Give a video platform its MP4 (and YouTube its title and tags). Returns a failure reason, or None."""
    if not adapter.needs_video:
        return None
    if adapter.name == "youtube":
        facts = build_facts(item, now, cfg.tz())
        post.video_title = youtube_title(item, facts)
        post.video_tags = youtube_tags(item, facts, str(cfg.brand.get("name") or "Hack2Rise"))
        post.text = youtube_description(post.text)
    if video is not None:
        post.video_path = str(video.path)
        post.cover_ms = video.cover_ms
        return None
    if dry_run:
        post.video_path = "(dry run: video not made)"
        return None
    return f"video could not be made: {video_error or 'unknown error'}"


# ---------------------------------------------------------------- instagram card


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=120, check=False)


def current_branch(cfg: Config) -> str:
    branch = os.environ.get("GITHUB_REF_NAME")
    if branch:
        return branch
    head = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=cfg.root)
    name = head.stdout.strip() if head.returncode == 0 else ""
    return name if name and name != "HEAD" else "main"


def push_card(cfg: Config, path: Path, sleep: SleepFn = time.sleep) -> str | None:
    """Commit + push the card so it has a public URL. Returns an error message or None."""
    rel = path.relative_to(cfg.root).as_posix()
    branch = current_branch(cfg)
    add = _git("add", rel, cwd=cfg.root)
    if add.returncode != 0:
        return f"git add failed: {add.stderr.strip()[:200]}"
    staged = _git("diff", "--cached", "--quiet", cwd=cfg.root)
    if staged.returncode != 0:
        commit = _git("commit", "-m", "chore: instagram card [skip ci]", cwd=cfg.root)
        if commit.returncode != 0:
            return f"git commit failed: {commit.stderr.strip()[:200]}"
    for attempt in range(1, 4):
        pull = _git("pull", "--rebase", "--autostash", "origin", branch, cwd=cfg.root)
        push = _git("push", "origin", f"HEAD:{branch}", cwd=cfg.root) if pull.returncode == 0 else pull
        if push.returncode == 0:
            return None
        log.warning("card push attempt %d failed: %s", attempt, redact(push.stderr.strip()[:200]))
        if pull.returncode != 0:
            _git("rebase", "--abort", cwd=cfg.root)
        sleep(attempt * 3)
    return "could not push the card to GitHub after 3 attempts"


def wait_public(session: requests.Session, url: str, sleep: SleepFn, timeout: float = 60) -> bool:
    waited = 0.0
    while waited <= timeout:
        try:
            resp = session.head(url, timeout=10, allow_redirects=True)
            if resp.status_code == 200:
                return True
        except requests.RequestException:
            pass
        sleep(5)
        waited += 5
    return False


def prepare_instagram(
    cfg: Config,
    item: Item,
    post: Post,
    session: requests.Session,
    dry_run: bool,
    sleep: SleepFn,
    poster: PosterSet | None = None,
    now: datetime | None = None,
) -> str | None:
    """Make the Instagram image (the poster fitted to 4:5..1.91:1, or the title card) and give it a public
    URL. Returns a skip reason, or None when ready."""
    use_poster = bool(cfg.platform("instagram").get("use_poster", True))
    path = make_instagram_image(item, cfg, poster if use_poster else None, now)
    post.image_path = str(path)
    if dry_run:
        post.image_url = "(dry run: card not pushed)"
        return None
    base = env("CARD_BASE_URL")
    visibility = os.environ.get("GITHUB_REPO_VISIBILITY", "").lower()
    repo = os.environ.get("GITHUB_REPOSITORY")
    branch = current_branch(cfg)
    if not base and visibility and visibility != "public":
        return "repository is private: Instagram needs a public image URL (make the repo public or set CARD_BASE_URL)"
    if not base and not repo:
        return "GITHUB_REPOSITORY not set: run inside GitHub Actions or set CARD_BASE_URL"
    error = push_card(cfg, path, sleep)
    if error:
        return error
    url = (
        f"{base.rstrip('/')}/{path.name}"
        if base
        else f"https://raw.githubusercontent.com/{repo}/{branch}/docs/cards/{path.name}"
    )
    if not wait_public(session, url, sleep):
        return f"card URL is not publicly reachable ({url}): is the repository public?"
    post.image_url = url
    return None


# ---------------------------------------------------------------- reporting


def write_step_summary(
    slot: int, item_of: dict[str, Item], results: list[Result], posts: dict[str, Post]
) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    icons = {"ok": "✅", "failed": "❌", "skipped": "⏭️", "dry_run": "🧪"}
    lines = [f"## Hack2Rise slot {slot}"]
    for item in {i.id: i for i in item_of.values()}.values():
        names = [name for name, chosen in item_of.items() if chosen.id == item.id]
        only = "" if len(names) == len(item_of) else f" ({', '.join(names)})"
        lines += [f"**Item:** [{item.title}]({item.url}){only}", ""]
    lines += ["", "| Platform | Status | Text from | Detail |", "|---|---|---|---|"]
    for r in results:
        origin = posts[r.platform].origin if r.platform in posts else "-"
        detail = redact(r.error or r.post_id or "").replace("|", "/")
        lines.append(f"| {r.platform} | {icons.get(r.status, '')} {r.status} | {origin} | {detail} |")
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


def log_results(results: list[Result]) -> None:
    log.info("results:")
    for r in results:
        log.info("  %-10s %-8s %s", r.platform, r.status, r.error or r.post_id or "")


# ---------------------------------------------------------------- main flow


def publish_one(
    cfg: Config,
    adapter: Adapter,
    post: Post,
    item: Item,
    slot: int,
    session: requests.Session,
    dry_run: bool,
    sleep: SleepFn,
    poster: PosterSet | None,
    now: datetime,
    video: VideoSet | None = None,
    video_error: str = "",
) -> Result:
    """Attach the image or video and publish one post. Never raises: every problem becomes a 'failed' Result."""
    adapter.slot = slot
    attach_poster(adapter, post, item, poster, dry_run)
    if post.problems:
        return Result(adapter.name, "failed", error="post failed validation: " + "; ".join(post.problems))
    try:
        reason = attach_video(cfg, adapter, post, item, video, video_error, dry_run, now)
    except Exception as exc:
        reason = f"video could not be attached: {exc!r}"
    if reason:
        return Result(adapter.name, "failed", error=redact(reason))
    if adapter.name == "instagram":
        try:
            reason = prepare_instagram(cfg, item, post, session, dry_run, sleep, poster, now)
        except Exception as exc:
            reason = f"card could not be prepared: {exc}"
        if reason:
            return Result(adapter.name, "failed", error=redact(reason))
    try:
        return adapter.publish(post)
    except Exception as exc:  # adapters already catch; this is the last guard
        return Result(adapter.name, "failed", error=redact(f"unexpected error: {exc!r}"))


def run(
    cfg: Config,
    *,
    slot: int,
    dry_run: bool = False,
    platforms: str | None = None,
    source_file: str | None = None,
    session: requests.Session | None = None,
    sleep: SleepFn = time.sleep,
    now: datetime | None = None,
) -> int:
    """Returns 0 on success / nothing to do, 1 when every attempted platform failed or the source broke."""
    install_redaction()
    session = session or make_session()
    now = now or datetime.now(UTC)
    top_n = int(cfg.get("source.top_n", 3))
    if not 1 <= slot <= top_n:
        raise ConfigError(f"--slot must be between 1 and {top_n}")
    selected = parse_platforms(platforms)
    state = State(cfg.root, max_entries=int(cfg.get("state.max_log_entries", 500)))
    notifier = Notifier(cfg, session, dry_run, sleep)
    mode = "DRY RUN" if dry_run else "LIVE"
    log.info("Hack2Rise poster: slot %d (%s), %s", slot, cfg.slot_label(slot), mode)

    order = {cls.name: i for i, cls in enumerate(ADAPTER_CLASSES)}
    results: list[Result] = []
    participating: list[Adapter] = []
    for adapter in build_adapters(cfg, session, dry_run, sleep):
        if selected is not None and adapter.name not in selected:
            continue
        runnable = adapter.flag() and (dry_run or not adapter.missing_secrets())
        if not runnable:
            results.append(Result(adapter.name, "skipped", error=adapter.skip_reason()))
            continue
        if dry_run and adapter.missing_secrets():
            log.info("%s: previewing without secrets (%s)", adapter.name, adapter.skip_reason())
        participating.append(adapter)

    try:
        items = fetch_items(cfg, session, source_file, dry_run)
    except SourceError as exc:
        log.error("source failed: %s", exc)
        annotate("error", f"Source failed: {exc}")
        notifier.send(f"❌ <b>Source failed</b> (slot {slot})\n{html.escape(redact(exc))}")
        write_step_summary(slot, {}, results, {})
        return 1

    items, closed = open_items(items, now)
    for gone in closed:
        reason = f"registration closed {gone.deadline.isoformat()}" if gone.deadline else "event is over"
        log.info("skipped (%s): %s", reason, gone.title)
    if not participating:
        message = "Nothing was posted: no platform is ready. Add its secrets and set enabled: true in config.yaml."
        log.warning(message)
        if not dry_run:
            annotate("warning", message)
        write_step_summary(slot, {}, results, {})
        return 0

    max_items = int(cfg.get("source.max_items", 10))
    items = items[:max_items]
    # Each platform moves through the list on its own, so one that keeps failing never holds up the others.
    choice = select_per_platform(items, slot, [a.name for a in participating], state, top_n, max_items)
    groups: dict[str, tuple[Item, list[Adapter]]] = {}
    for adapter in participating:
        chosen = choice[adapter.name]
        if chosen is None:
            results.append(Result(adapter.name, "skipped", error="nothing new to post here"))
        else:
            groups.setdefault(chosen.id, (chosen, []))[1].append(adapter)
    if not groups:
        why = f"every open item up to rank {max_items} is already posted" if items else "every event in it has closed"
        log.info("nothing to post: %s", why)
        if not dry_run:
            annotate("warning", f"Nothing to post: {why}. Add new events to the sheet.")
            if slot == 1:  # once a day, not three times
                notifier.send(f"📭 <b>Nothing left to post</b>: {why}.\nAdd new events to your sheet.")
        write_step_summary(slot, {}, results, {})
        return 0

    posts: dict[str, Post] = {}
    item_of: dict[str, Item] = {}
    attempted = 0
    succeeded = 0
    save_failed = False
    work_dir = Path(tempfile.mkdtemp(prefix="hack2rise-poster-"))
    try:
        for platform, secret in TOKEN_SECRETS:
            token = env(secret)
            if token and not dry_run:
                state.touch_token(platform, token, now.date())
        style = load_style_guide(cfg)
        writer = AIWriter(cfg, style, session, now)
        banned = parse_banned_phrases(style)

        for item, adapters in groups.values():
            log.info("selected #%d: %s (%s) for %s", item.rank, item.title, item.url,
                     ", ".join(a.name for a in adapters))
            poster: PosterSet | None = None
            if any(a.wants_poster() or a.name == "instagram" or a.needs_video for a in adapters):
                poster = get_poster(cfg, item, session, dry_run, work_dir)
            with_poster = poster is not None or (dry_run and bool(item.image_url) and cfg.get("poster.enabled", True))
            posts.update(
                build_posts(cfg, item, slot, adapters, Renderer(cfg, now), writer, banned, bool(with_poster))
            )
            video: VideoSet | None = None
            video_error = ""
            if any(a.needs_video for a in adapters):  # made once, after the text, for every video platform
                video, video_error = get_video(cfg, item, session, dry_run, work_dir, poster, now)
            for adapter in adapters:
                item_of[adapter.name] = item
                post = posts[adapter.name]
                result = publish_one(cfg, adapter, post, item, slot, session, dry_run, sleep, poster, now,
                                     video, video_error)
                results.append(result)
                if result.status in ("ok", "failed"):
                    attempted += 1
                if result.status == "ok":
                    succeeded += 1
                    state.record(item.id, adapter.name, result.post_id, slot)
                    try:  # saved after every post: even a killed run remembers what went out
                        state.save()
                    except Exception as exc:
                        log.warning("state not saved yet (%s): trying again at the end", exc)
                elif result.status == "failed":
                    log.error("%s failed: %s", adapter.name, result.error)
                    annotate("error", f"{adapter.name} failed: {result.error}")
                    notifier.platform_failed(adapter.name, item.title, result.error or "unknown error")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if not dry_run:
            try:
                state.save()
            except Exception as exc:  # the posts went out; losing the log risks a repeat, so shout about it
                save_failed = True
                log.error("could not save state/posted_log.json: %s", exc)
                notifier.send(f"⚠️ <b>State not saved</b> (slot {slot}): {redact(exc)}\n"
                              "The next run may repeat today's posts. Check the Actions log.")

    results.sort(key=lambda r: order.get(r.platform, 99))
    log_results(results)
    write_step_summary(slot, item_of, results, posts)
    if save_failed:
        return 1
    if attempted and not succeeded:
        log.error("every attempted platform failed")
        return 1
    return 0
