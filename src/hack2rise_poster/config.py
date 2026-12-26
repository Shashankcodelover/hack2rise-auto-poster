"""Configuration, environment access, logging and secret redaction."""

from __future__ import annotations

import copy
import logging
import os
import re
import sys
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import yaml

# Every environment value the owner can provide. Must match .env.example (enforced by a test).
ENV_NAMES: tuple[str, ...] = (
    "SHEET_CSV_URL",
    "SOURCE_URL",
    "SITE_URL",
    "GEMINI_API_KEY",
    "DISCORD_WEBHOOK_URL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHANNEL_ID",
    "TELEGRAM_OWNER_CHAT_ID",
    "LINKEDIN_ACCESS_TOKEN",
    "LINKEDIN_PERSON_URN",
    "IG_USER_ID",
    "IG_ACCESS_TOKEN",
    "IG_API_HOST",
    "IG_API_VERSION",
    "CARD_BASE_URL",
    "BLUESKY_HANDLE",
    "BLUESKY_APP_PASSWORD",
    "MASTODON_INSTANCE",
    "MASTODON_ACCESS_TOKEN",
    "YT_CLIENT_ID",
    "YT_CLIENT_SECRET",
    "YT_REFRESH_TOKEN",
    "GH_PAT",
)

# Values that must never appear in logs, alerts or results.
SECRET_NAMES: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "DISCORD_WEBHOOK_URL",
    "TELEGRAM_BOT_TOKEN",
    "LINKEDIN_ACCESS_TOKEN",
    "IG_ACCESS_TOKEN",
    "BLUESKY_APP_PASSWORD",
    "MASTODON_ACCESS_TOKEN",
    "YT_CLIENT_SECRET",
    "YT_REFRESH_TOKEN",
    "GH_PAT",
    "SHEET_CSV_URL",
)

DEFAULTS: dict[str, Any] = {
    "brand": {
        "name": "Hack2Rise",
        "site_url": "",
        "tagline": "",
        "cta": "",
        "color": "#FAF9F5",
        "ink": "#141413",
        "accent": "#B4532A",
        "hashtags": [],
    },
    "timezone": "Asia/Kolkata",
    "source": {"type": "auto", "top_n": 3, "max_items": 10, "timeout": 20, "date_order": "dmy"},
    "slots": {1: "09:00 IST", 2: "13:00 IST", 3: "18:00 IST"},
    "ai": {
        "enabled": True,
        "models": ["gemini-flash-latest", "gemini-3.8-flash", "gemini-flash-lite-latest", "gemini-3.1-flash-lite"],
        "discover": True,
        "timeout": 45,
        "max_seconds": 180,
    },
    "poster": {"enabled": True, "max_download_mb": 15, "timeout": 20},
    "video": {
        "seconds": 15,
        "music": "auto",
        "use_clip": True,
        "max_clip_seconds": 55,
        "clip_overlay": True,
        "max_download_mb": 200,
        "download_timeout": 120,
        "timeout": 300,
    },
    "platforms": {
        "discord": {
            "enabled": True,
            "username": "Hack2Rise",
            "max_chars": 2000,
            "max_hashtags": 0,
            "attach_poster": True,
        },
        "telegram": {
            "enabled": True,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "max_chars": 4096,
            "caption_limit": 1024,
            "max_hashtags": 0,
            "attach_poster": True,
        },
        "whatsapp": {"enabled": True, "max_chars": 1500, "max_hashtags": 0, "attach_poster": True},
        "linkedin": {
            "enabled": False,
            "version": "auto",
            "max_chars": 2800,
            "max_hashtags": 2,
            "attach_poster": True,
        },
        "instagram": {
            "enabled": False,
            "api_host": "graph.facebook.com",
            "api_version": "v25.0",
            "max_chars": 2200,
            "max_hashtags": 2,
            "poll_timeout": 60,
            "poll_interval": 2,
            "require_url": False,
            "use_poster": True,
        },
        "bluesky": {
            "enabled": False,
            "service": "https://bsky.social",
            "max_chars": 300,
            "max_hashtags": 2,
            "attach_poster": True,
        },
        "mastodon": {"enabled": False, "max_chars": 500, "max_hashtags": 2, "attach_poster": True},
        "youtube": {
            "enabled": False,
            "privacy": "public",
            "category_id": "28",
            "made_for_kids": False,
            "notify_subscribers": True,
            "language": "en",
            "max_chars": 1500,
            "max_hashtags": 3,
            "upload_attempts": 5,
            "upload_timeout": 600,
        },
        "instagram_reels": {
            "enabled": False,
            "max_chars": 2200,
            "max_hashtags": 2,
            "require_url": False,
            "share_to_feed": True,
            "poll_timeout": 300,
            "poll_interval": 5,
            "upload_timeout": 600,
        },
        "x": {"enabled": False},
    },
    "http": {"max_attempts": 3, "backoff_base": 1.0, "timeout": 20, "max_retry_wait": 60},
    "state": {"max_log_entries": 5000},
    "tokens": {"warn_days_before_expiry": 14, "linkedin_lifetime_days": 60, "instagram_lifetime_days": 60},
}

log = logging.getLogger("hack2rise_poster")


class ConfigError(Exception):
    """Invalid configuration: the run exits with code 2."""


def env(name: str) -> str | None:
    """Return a stripped environment value, or None when unset/empty."""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def load_dotenv(path: Path) -> None:
    """Minimal .env reader for local runs. Never overrides real environment variables."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


def _merge(base: dict, override: dict) -> dict:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


class Config:
    """Merged config.yaml + defaults, plus the repository root it was loaded from."""

    def __init__(self, data: dict[str, Any], root: Path):
        self.data = data
        self.root = root

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def platform(self, name: str) -> dict[str, Any]:
        return self.data.get("platforms", {}).get(name, {}) or {}

    @property
    def brand(self) -> dict[str, Any]:
        return self.data["brand"]

    def slot_label(self, slot: int) -> str:
        slots = self.data.get("slots", {})
        return str(slots.get(slot) or slots.get(str(slot)) or f"slot {slot}")

    def tz(self) -> tzinfo:
        return resolve_tz(str(self.data.get("timezone", "UTC")))


def resolve_tz(name: str) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # Windows without tzdata: IST has no DST, so a fixed offset is exact
        if name == "Asia/Kolkata":
            return timezone(timedelta(hours=5, minutes=30), "IST")
        return UTC


def find_root(root: str | Path | None = None) -> Path:
    return Path(root or os.environ.get("HACK2RISE_ROOT") or Path.cwd()).resolve()


def load_config(root: str | Path | None = None) -> Config:
    base = find_root(root)
    load_dotenv(base / ".env")
    data = copy.deepcopy(DEFAULTS)
    path = base / "config.yaml"
    if path.is_file():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"config.yaml is not valid YAML: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError("config.yaml must be a mapping of settings")
        _merge(data, loaded)
    site = env("SITE_URL")
    if site:  # lets the owner move to a new domain from GitHub settings, without a commit
        data["brand"]["site_url"] = site
    _validate(data)
    return Config(data, base)


def _validate(data: dict[str, Any]) -> None:
    stype = data["source"].get("type")
    if stype not in ("auto", "rss", "sheet_csv"):
        raise ConfigError(f"source.type must be auto, rss or sheet_csv (got {stype!r})")
    for key in ("top_n", "max_items"):
        if not isinstance(data["source"].get(key), int) or data["source"][key] < 1:
            raise ConfigError(f"source.{key} must be a positive integer")
    if str(data["source"].get("date_order", "dmy")).lower() not in ("dmy", "mdy"):
        raise ConfigError("source.date_order must be dmy (20/12/2026) or mdy (12/20/2026)")
    models = data["ai"].get("models")
    if not isinstance(models, list) or not all(isinstance(m, str) and m for m in models):
        raise ConfigError("ai.models must be a list of model names")
    for name, settings in (data.get("platforms") or {}).items():
        if not isinstance(settings, dict):
            raise ConfigError(f"platforms.{name} must be a mapping")
        for flag in ("enabled", "attach_poster", "use_poster", "require_url", "disable_web_page_preview"):
            if flag in settings and not isinstance(settings[flag], bool):
                raise ConfigError(f"platforms.{name}.{flag} must be true or false")
        for number in ("max_chars", "caption_limit", "poll_timeout", "poll_interval"):
            if number in settings and not _positive(settings[number]):
                raise ConfigError(f"platforms.{name}.{number} must be a positive number")
        tags = settings.get("max_hashtags")
        if tags is not None and (not isinstance(tags, int) or isinstance(tags, bool) or tags < 0):
            raise ConfigError(f"platforms.{name}.max_hashtags must be 0 or more")
    for key in ("max_attempts", "backoff_base", "timeout", "max_retry_wait"):
        if not _positive(data["http"].get(key)):
            raise ConfigError(f"http.{key} must be a positive number")
    if not _positive(data["poster"].get("max_download_mb")) or not _positive(data["poster"].get("timeout")):
        raise ConfigError("poster.max_download_mb and poster.timeout must be positive numbers")
    for colour in ("color", "ink", "accent"):
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", str(data["brand"].get(colour, ""))):
            raise ConfigError(f"brand.{colour} must look like #B4532A")
    site = str(data["brand"].get("site_url") or "")
    if site and not re.fullmatch(r"https?://[^\s<>\"']+", site):
        raise ConfigError(f"brand.site_url must be a full http(s) link (got {site!r})")
    for key in ("timeout", "max_seconds"):
        if not _positive(data["ai"].get(key)):
            raise ConfigError(f"ai.{key} must be a positive number of seconds")
    if not isinstance(data["ai"].get("discover", True), bool):
        raise ConfigError("ai.discover must be true or false")
    slots = data.get("slots")
    if not isinstance(slots, dict):
        raise ConfigError("slots must be a mapping like {1: '09:00 IST'}")


def _positive(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value > 0


# ---------------------------------------------------------------- redaction / logging

_PATTERNS = (
    re.compile(r"(bot)\d{5,}:[A-Za-z0-9_-]{20,}"),
    re.compile(r"(access_token=)[^&\s\"']+"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(api/webhooks/\d+/)[A-Za-z0-9_-]+"),
    re.compile(r"([?&]key=)[A-Za-z0-9_-]{16,}"),
    re.compile(r"(\"password\":\s*\")[^\"]+"),
)


def redact(text: object) -> str:
    """Remove every known secret value and token-shaped string from text."""
    out = str(text)
    for name in SECRET_NAMES:
        value = env(name)
        if value and len(value) >= 6:
            out = out.replace(value, "***")
    for pattern in _PATTERNS:
        out = pattern.sub(lambda m: m.group(1) + "***", out)
    return out


_redaction_installed = False


def install_redaction() -> None:
    """Redact every log record at creation time, so every handler (including tests) sees clean text."""
    global _redaction_installed
    if _redaction_installed:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            return record
        record.msg = redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
        return record

    logging.setLogRecordFactory(factory)
    _redaction_installed = True


class _TzFormatter(logging.Formatter):
    def __init__(self, fmt: str, tz: tzinfo):
        super().__init__(fmt)
        self._tz = tz

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        stamp = datetime.fromtimestamp(record.created, self._tz)
        return stamp.strftime("%Y-%m-%d %H:%M:%S %Z")


def setup_logging(verbose: bool = False, tz_name: str = "Asia/Kolkata") -> None:
    install_redaction()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: S110 - non-reconfigurable streams are fine as they are
            pass
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_TzFormatter("%(asctime)s %(levelname)s %(message)s", resolve_tz(tz_name)))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
