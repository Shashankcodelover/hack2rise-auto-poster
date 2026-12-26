"""CLI: run | dry-run | preview | test-credentials | health | token-issued | youtube-auth."""

from __future__ import annotations

import argparse
import html
import logging
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import requests

from .adapters.base import make_session, request_with_retry
from .ai import GEMINI_BASE, flash_text_models
from .card import PosterError, download_image
from .config import Config, ConfigError, env, install_redaction, load_config, redact, setup_logging
from .notify import Notifier, annotate
from .runner import TOKEN_SECRETS, build_adapters, run
from .sources import SourceError, fetch_items
from .state import State

log = logging.getLogger("hack2rise_poster")


# ---------------------------------------------------------------- health


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def refresh_instagram(cfg, state: State, token: str, meta: dict, session: requests.Session, today: date):
    """Refresh an Instagram Login token and update the GitHub secret. Needs GH_PAT; never raises."""
    pat, repo = env("GH_PAT"), os.environ.get("GITHUB_REPOSITORY")
    host = env("IG_API_HOST") or cfg.platform("instagram").get("api_host", "graph.facebook.com")
    if not pat or not repo:
        return None
    if host != "graph.instagram.com":
        log.info("instagram auto-refresh needs an Instagram Login token (IG_API_HOST=graph.instagram.com)")
        return None
    issued = _parse_date(meta.get("issued"))
    if issued is not None and (today - issued).days < 1:
        return None
    try:
        resp = request_with_retry(
            session,
            "GET",
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": token},
            idempotent=True,
            timeout=20,
        )
        data = resp.json() if resp.ok else {}
    except (requests.RequestException, ValueError) as exc:
        log.warning("instagram token refresh failed: %s", redact(exc))
        return None
    new = data.get("access_token")
    if not new:
        log.warning("instagram token refresh failed: HTTP %s", resp.status_code)
        return None
    proc = subprocess.run(
        ["gh", "secret", "set", "IG_ACCESS_TOKEN", "--repo", repo],
        input=new,
        text=True,
        capture_output=True,
        env={**os.environ, "GH_TOKEN": pat},
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        log.warning("could not update the IG_ACCESS_TOKEN secret: %s", redact(proc.stderr.strip()[:300]))
        return None
    expires_in = data.get("expires_in")
    expires = today + (timedelta(seconds=int(expires_in)) if expires_in else timedelta(days=60))
    log.info("instagram token refreshed and GitHub secret updated (valid until %s)", expires)
    return state.set_token_issued("instagram", new, today, expires)


def check_live_platforms(cfg, session: requests.Session, notifier: Notifier) -> list[str]:
    """Test every platform that is switched on with its secrets set; alert the owner about broken ones."""
    broken: list[str] = []
    for adapter in build_adapters(cfg, session, dry_run=False):
        if not adapter.enabled():
            continue
        try:
            ok, message = adapter.check_credentials()
        except requests.RequestException as exc:  # a network blip is not a broken credential
            log.warning("%s: could not be checked: %s", adapter.name, redact(exc))
            continue
        except Exception as exc:
            ok, message = False, str(exc)
        message = redact(message)
        log.info("%s: %s (%s)", adapter.name, "ok" if ok else "BROKEN", message)
        if not ok:
            broken.append(adapter.name)
            annotate("error", f"{adapter.name} credential check failed: {message}")
            notifier.send(f"⚠️ <b>{html.escape(adapter.title)}</b> stopped working\n{html.escape(message)[:600]}")
    return broken


def cmd_health(cfg, session: requests.Session | None = None, now: datetime | None = None) -> int:
    install_redaction()
    session = session or make_session()
    now = now or datetime.now(UTC)
    today = now.date()
    state = State(cfg.root, max_entries=int(cfg.get("state.max_log_entries", 500)))
    notifier = Notifier(cfg, session)
    warn_days = int(cfg.get("tokens.warn_days_before_expiry", 7))
    for platform, secret in TOKEN_SECRETS:
        token = env(secret)
        if not token:
            log.info("%s: no token configured", platform)
            continue
        meta = state.touch_token(platform, token, today)
        if _parse_date(meta.get("issued")) is None:  # hand-edited or corrupt entry: start counting again
            log.warning("%s: unreadable issue date in state/token_meta.json, resetting to today", platform)
            meta = state.set_token_issued(platform, token, today)
        if platform == "instagram":
            meta = refresh_instagram(cfg, state, token, meta, session, today) or meta
        issued = _parse_date(meta.get("issued")) or today
        lifetime = int(cfg.get(f"tokens.{platform}_lifetime_days", 60))
        expires = _parse_date(meta.get("expires")) or issued + timedelta(days=lifetime)
        left = (expires - today).days
        log.info("%s token: first seen %s, expires about %s (%d days left)", platform, issued, expires, left)
        if left <= warn_days:
            title = {"linkedin": "LinkedIn", "instagram": "Instagram"}[platform]
            notifier.send(
                f"⚠️ <b>{title} token</b> expires in {max(left, 0)} day(s) (around {expires}).\n"
                f"Renew it (README → {title}), then update the GitHub secret {secret}."
            )
    check_live_platforms(cfg, session, notifier)
    problem = dead_link(session, cfg.brand["site_url"]) if cfg.brand.get("site_url") else None
    if problem:
        log.error("site link: %s", problem)
        annotate("error", f"The site link in every post is broken: {problem}")
        notifier.send(f"⚠️ <b>The link in every post is broken</b>\n{html.escape(problem)}\n"
                      "Fix the site, or set the repository variable SITE_URL to the right address.")
    heartbeat = cfg.root / "state" / "heartbeat.txt"
    heartbeat.parent.mkdir(parents=True, exist_ok=True)
    heartbeat.write_text(now.replace(microsecond=0).isoformat() + "\n", encoding="utf-8")
    state.save()
    return 0


# ---------------------------------------------------------------- credentials


def _check_gemini(cfg, session: requests.Session) -> tuple[str, str]:
    resp = session.get(
        f"{GEMINI_BASE}/models", params={"pageSize": 1000},
        headers={"x-goog-api-key": env("GEMINI_API_KEY") or ""}, timeout=20,
    )
    if resp.status_code != 200:
        return "FAIL", f"HTTP {resp.status_code}"
    listing = resp.json()
    names = {m.get("name", "").split("/")[-1] for m in listing.get("models", []) if isinstance(m, dict)}
    wanted = list(cfg.get("ai.models", []))
    have = [m for m in wanted if m in names]
    missing = [m for m in wanted if m not in names]
    if not have:
        found = flash_text_models(listing)[:3]
        if found and cfg.get("ai.discover", True):
            return "WARN", f"none of {wanted} is listed; discovery will use {', '.join(found)}: update ai.models"
        return "FAIL", f"key works, but none of {wanted} is available: edit ai.models in config.yaml"
    return "OK", "models: " + ", ".join(have) + (f" (not available: {', '.join(missing)})" if missing else "")


def _check_posters(cfg, session: requests.Session, items) -> tuple[str, str]:
    """Try to download the poster of each of today's top items, exactly as a live run would."""
    top = [i for i in items if i.rank <= int(cfg.get("source.top_n", 3))]
    with_link = [i for i in top if i.image_url]
    if not with_link:
        return "-", "no poster links in today's top items (Instagram uses the generated card)"
    problems: list[str] = []
    max_bytes = int(float(cfg.get("poster.max_download_mb", 15)) * 1024 * 1024)
    for item in with_link:
        try:
            download_image(item.image_url, session, max_bytes, float(cfg.get("poster.timeout", 20)))
        except PosterError as exc:
            problems.append(f"#{item.rank}: {exc}")
    ok = len(with_link) - len(problems)
    detail = f"{ok}/{len(with_link)} poster link(s) work"
    if problems:
        return "WARN", detail + " (those posts go out without a poster): " + "; ".join(problems)
    return "OK", detail


def dead_link(session: requests.Session, url: str) -> str | None:
    """Why students cannot open this page, or None. Only clear answers count: many sites refuse bots."""
    try:
        resp = session.get(url, timeout=15, stream=True)
    except requests.RequestException as exc:
        log.warning("link could not be checked: %s", redact(exc))
        return None
    with resp:
        if resp.status_code in (404, 410):
            return f"{url} does not exist (HTTP {resp.status_code})"
        if resp.status_code == 401:
            return f"{url} asks for a login (HTTP 401): make the site public"
    return None


def _check_links(cfg, session: requests.Session, items) -> tuple[str, str]:
    """Open the brand site and the link of each of today's top items, as a student would."""
    top = [i.url for i in items if i.rank <= int(cfg.get("source.top_n", 3))]
    links = list(dict.fromkeys(u for u in [cfg.brand.get("site_url"), *top] if u))
    problems = [p for p in (dead_link(session, u) for u in links) if p]
    if problems:
        return "FAIL", "; ".join(problems)
    return "OK", f"no dead links among {len(links)} (site and today's top items)"


def write_check_summary(rows: list[tuple[str, str, str]]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    icons = {"OK": "✅", "FAIL": "❌", "WARN": "⚠️", "-": "➖"}
    lines = ["## Hack2Rise credential check", "", "| Check | Status | Detail |", "|---|---|---|"]
    lines += [f"| {n} | {icons.get(st, '')} {st} | {redact(d).replace('|', '/')} |" for n, st, d in rows]
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


def cmd_test_credentials(cfg, session: requests.Session | None = None) -> int:
    """Check every configured platform, the AI key, the source and the poster links. Posts nothing.

    FAIL (exit 1) means something configured will not work. WARN means it works with a fallback.
    """
    install_redaction()
    session = session or make_session()
    rows: list[tuple[str, str, str]] = []
    for adapter in build_adapters(cfg, session, dry_run=False):
        if adapter.name == "x":
            continue
        missing = adapter.missing_secrets()
        if len(missing) == len(adapter.required_secrets):
            if adapter.flag():
                rows.append((adapter.name, "WARN", "enabled in config.yaml but no secrets set: it will be skipped"))
            else:
                rows.append((adapter.name, "-", "not configured"))
            continue
        if missing:
            rows.append((adapter.name, "FAIL", "missing " + ", ".join(missing)))
            continue
        try:
            ok, message = adapter.check_credentials()
        except Exception as exc:
            ok, message = False, redact(exc)
        note = "" if adapter.flag() else "  (works; set enabled: true in config.yaml to post)"
        if adapter.name == "instagram" and ok and not env("CARD_BASE_URL"):
            visibility = os.environ.get("GITHUB_REPO_VISIBILITY", "").lower()
            if visibility and visibility != "public":
                ok, message = False, message + "; the repository is private, so Instagram cannot fetch the image"
        rows.append((adapter.name, "OK" if ok else "FAIL", redact(message) + note))
    video_on = [a.name for a in build_adapters(cfg, session, dry_run=True) if a.needs_video and a.flag()]
    if video_on:
        from .video import VideoError, ffmpeg_version

        try:
            rows.append(("video", "OK", f"{ffmpeg_version()[:60]} (for {', '.join(video_on)})"))
        except VideoError as exc:
            rows.append(("video", "FAIL", f"{exc} (needed by {', '.join(video_on)})"))
    if env("GEMINI_API_KEY"):
        try:
            rows.append(("gemini", *_check_gemini(cfg, session)))
        except Exception as exc:
            rows.append(("gemini", "FAIL", redact(exc)))
    else:
        rows.append(("gemini", "-", "not configured (templates will be used)"))
    try:
        items = fetch_items(cfg, session)
        top = items[0].title[:60] if items else "?"
        rows.append(("source", "OK", f"{len(items)} item(s); top: {top}"))
        rows.append(("links", *_check_links(cfg, session, items)))
        if cfg.get("poster.enabled", True):
            rows.append(("posters", *_check_posters(cfg, session, items)))
    except (SourceError, ConfigError) as exc:
        rows.append(("source", "FAIL", redact(exc)))
    except Exception as exc:
        rows.append(("source", "FAIL", redact(f"unexpected error: {exc!r}")))

    color = sys.stdout.isatty()
    paint = {"OK": "\033[32m", "FAIL": "\033[31m", "WARN": "\033[33m", "-": "\033[90m"}
    print(f"\n{'check':<10} {'status':<6} detail")
    print("-" * 72)
    for name, status, detail in rows:
        shown = f"{paint[status]}{status:<6}\033[0m" if color else f"{status:<6}"
        print(f"{name:<10} {shown} {detail}")
    print()
    write_check_summary(rows)
    return 1 if any(status == "FAIL" for _, status, _ in rows) else 0


def cmd_preview(cfg, out: str | None, source_file: str | None, use_ai: bool, videos: bool | None = None) -> int:
    from .preview import build_preview

    try:
        page = build_preview(cfg, Path(out) if out else None, source_file=source_file, use_ai=use_ai, videos=videos)
    except SourceError as exc:
        log.error("source failed: %s", redact(exc))
        return 1
    print(f"\nPreview written: {page}\nOpen it in a browser. Nothing was posted.\n")
    return 0


def cmd_token_issued(cfg, platform: str, when: str | None) -> int:
    secret = dict(TOKEN_SECRETS)[platform]
    token = env(secret)
    if not token:
        log.error("%s is not set in the environment", secret)
        return 2
    issued = date.fromisoformat(when) if when else datetime.now(UTC).date()
    state = State(cfg.root)
    state.set_token_issued(platform, token, issued)
    state.save()
    log.info("%s token issue date recorded as %s", platform, issued)
    return 0


# ---------------------------------------------------------------- entry point


def cmd_youtube_auth() -> int:
    """Print a YT_REFRESH_TOKEN for the GitHub secret. Run once on your own computer (it opens a browser)."""
    import getpass

    from .youtube_auth import AuthError, get_refresh_token

    client_id = env("YT_CLIENT_ID") or input("YT_CLIENT_ID (OAuth client ID, ends in .apps.googleusercontent.com): ")
    client_secret = env("YT_CLIENT_SECRET") or getpass.getpass("YT_CLIENT_SECRET (hidden while you paste): ")
    if not client_id.strip() or not client_secret.strip():
        print("Both values are needed: Google Cloud -> APIs & Services -> Credentials -> your Desktop app client.")
        return 2
    try:
        token = get_refresh_token(client_id.strip(), client_secret.strip())
    except AuthError as exc:
        print(f"\nNot finished: {exc}")
        return 1
    except requests.RequestException as exc:
        print(f"\nNetwork error while talking to Google: {redact(exc)}")
        return 1
    print("\nSigned in. Save this as the GitHub secret YT_REFRESH_TOKEN (Settings -> Secrets and variables -> "
          "Actions -> New repository secret), then delete it from this window:\n")
    print(token)
    print("\nKeep it private: it lets the bot upload to your channel. Revoke it any time at "
          "myaccount.google.com/permissions.\n")
    return 0


def _add_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--slot", type=int, default=1, help="1-3: which ranked item to post")
    parser.add_argument("--platforms", default="", help="comma list (e.g. discord,telegram); empty = all")
    parser.add_argument("--source-file", default=None, help="local RSS/CSV file instead of the configured URL")
    parser.add_argument("-v", "--verbose", action="store_true")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hack2rise_poster", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run", help="post the item for a slot")
    _add_run_args(run_parser)
    run_parser.add_argument("--dry-run", action="store_true", help="log payloads, post nothing")
    _add_run_args(sub.add_parser("dry-run", help="same as run --dry-run"))
    preview_parser = sub.add_parser("preview", help="write preview/index.html: every post for every slot")
    preview_parser.add_argument("--source-file", default=None, help="local RSS/CSV file instead of the configured URL")
    preview_parser.add_argument("--out", default=None, help="output folder (default: preview/)")
    preview_parser.add_argument("--ai", action="store_true", help="ask Gemini as a live run would (needs the key)")
    preview_parser.add_argument("--video", dest="videos", action="store_true", default=None,
                                help="also make each slot's Shorts/Reels video (default: when a video platform is on)")
    preview_parser.add_argument("--no-video", dest="videos", action="store_false", help="skip the videos")
    preview_parser.add_argument("-v", "--verbose", action="store_true")
    sub.add_parser("test-credentials", help="check every configured platform without posting")
    sub.add_parser("health", help="token expiry warnings + heartbeat")
    token_parser = sub.add_parser("token-issued", help="record when you created a LinkedIn/Instagram token")
    token_parser.add_argument("platform", choices=[p for p, _ in TOKEN_SECRETS])
    token_parser.add_argument("date", nargs="?", help="YYYY-MM-DD (default today)")
    sub.add_parser("youtube-auth", help="one-time YouTube sign-in on your computer: prints YT_REFRESH_TOKEN")
    args = parser.parse_args(argv)

    setup_logging(getattr(args, "verbose", False))
    if args.command == "youtube-auth":  # needs no config.yaml: runs anywhere the package is installed
        return cmd_youtube_auth()
    cfg: Config | None = None
    try:
        cfg = load_config()
        if args.command in ("run", "dry-run"):
            dry = args.command == "dry-run" or args.dry_run
            return run(cfg, slot=args.slot, dry_run=dry, platforms=args.platforms, source_file=args.source_file)
        if args.command == "preview":
            return cmd_preview(cfg, args.out, args.source_file, args.ai, args.videos)
        if args.command == "test-credentials":
            return cmd_test_credentials(cfg)
        if args.command == "health":
            return cmd_health(cfg)
        return cmd_token_issued(cfg, args.platform, args.date)
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        _alert(cfg, args, f"⚠️ <b>Hack2Rise poster stopped</b>: configuration error\n{html.escape(redact(exc))}")
        return 2
    except Exception as exc:  # last line of defence: log it, tell the owner, exit non-zero
        log.exception("unexpected error: %s", redact(repr(exc)))
        _alert(cfg, args, f"💥 <b>Hack2Rise poster crashed</b> ({args.command})\n{html.escape(redact(repr(exc)))}")
        return 1


def _alert(cfg: Config | None, args: argparse.Namespace, text: str) -> None:
    """Best-effort owner alert for a run that could not finish. Never raises; silent in dry runs."""
    dry = args.command in ("dry-run", "token-issued", "preview", "youtube-auth") or getattr(args, "dry_run", False)
    if cfg is None or dry:
        return
    try:
        from .notify import Notifier as _Notifier  # local: keeps a broken notifier from masking the error

        _Notifier(cfg).send(text)
    except Exception as exc:
        log.error("could not alert the owner: %s", redact(exc))


if __name__ == "__main__":
    sys.exit(main())
