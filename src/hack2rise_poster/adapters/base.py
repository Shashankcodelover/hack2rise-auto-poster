"""Adapter base class, HTTP retry policy and shared helpers."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from typing import Any

import requests
from urllib3.exceptions import NameResolutionError, NewConnectionError

from ..config import Config, env, redact
from ..models import Post, Result

log = logging.getLogger("hack2rise_poster")

USER_AGENT = "Hack2RisePoster/1.0 (+https://github.com/features/actions)"

SleepFn = Callable[[float], None]


class PublishError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


def parse_retry_after(resp: requests.Response) -> float | None:
    """Seconds to wait from a Retry-After header or a JSON retry_after (Discord, Telegram)."""
    header = resp.headers.get("Retry-After")
    if header:
        try:
            return max(0.0, float(header))
        except ValueError:
            try:
                when = parsedate_to_datetime(header)
                return max(0.0, when.timestamp() - time.time())
            except (TypeError, ValueError):
                pass
    try:
        data = resp.json()
    except ValueError:
        return None
    if isinstance(data, dict):
        if isinstance(data.get("retry_after"), int | float):
            return float(data["retry_after"])
        params = data.get("parameters")
        if isinstance(params, dict) and isinstance(params.get("retry_after"), int | float):
            return float(params["retry_after"])
    return None


def _never_reached_server(exc: requests.RequestException) -> bool:
    """True when the request certainly was not delivered, so even a POST can be retried safely."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(reason, NewConnectionError | NameResolutionError)


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    max_attempts: int = 3,
    backoff: float = 1.0,
    max_wait: float = 120.0,
    sleep: SleepFn = time.sleep,
    idempotent: bool = False,
    **kwargs: Any,
) -> requests.Response:
    """Send with up to max_attempts tries.

    429 waits Retry-After / retry_after, 5xx backs off exponentially, 2xx and other 4xx return at once.
    504 means "no answer in time", so the request may have landed: it is treated like a network error.
    Network errors are retried only when the request is idempotent or never reached the server,
    so a POST that may have landed is never sent twice.
    """
    resp: requests.Response | None = None
    for attempt in range(1, max_attempts + 1):
        delay = backoff * (2 ** (attempt - 1))
        try:
            resp = session.request(method, url, **kwargs)
        except requests.RequestException as exc:
            retryable = idempotent or _never_reached_server(exc)
            if not retryable or attempt == max_attempts:
                raise
            log.warning("network error (attempt %d/%d): %s", attempt, max_attempts, redact(exc))
            sleep(delay)
            continue
        if 200 <= resp.status_code < 300:
            return resp
        if attempt == max_attempts:
            return resp
        if resp.status_code == 429:
            wait = parse_retry_after(resp)
            wait = delay if wait is None else wait
            log.warning("rate limited (429), waiting %.1fs before retry", min(wait, max_wait))
            sleep(min(wait, max_wait))
            continue
        if resp.status_code == 504 and not idempotent:
            return resp
        if resp.status_code >= 500:
            log.warning("server error %d (attempt %d/%d), retrying", resp.status_code, attempt, max_attempts)
            sleep(delay)
            continue
        return resp
    assert resp is not None
    return resp


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def split_message(text: str, limit: int) -> list[str]:
    """Split into chunks <= limit at paragraph, then sentence, then word boundaries."""
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    for para in text.split("\n\n"):
        if len(para) <= limit:
            pieces.append(para)
            continue
        for sentence in _SENTENCE_END.split(para):
            while len(sentence) > limit:
                cut = sentence.rfind(" ", 0, limit)
                cut = cut if cut > limit // 2 else limit
                pieces.append(sentence[:cut].rstrip())
                sentence = sentence[cut:].lstrip()
            pieces.append(sentence)
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current}\n\n{piece}" if current else piece
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


def short_body(resp: requests.Response, limit: int = 300) -> str:
    try:
        text = resp.text
    except Exception:
        return ""
    return redact(" ".join(text.split())[:limit])


def safe_json(resp: requests.Response) -> dict[str, Any]:
    """Parse a JSON object body; anything else becomes {}.

    Used on success responses so an odd body can never turn a post that already went out into a
    'failure' (which would make the next run post it again).
    """
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def image_rejected(resp: requests.Response) -> bool:
    """A definite 'no' to the image itself (bad size/format): safe to send the post again without it.

    Auth (401/403), rate limits (429) and server errors are not image problems and are not retried this way.
    """
    return 400 <= resp.status_code < 500 and resp.status_code not in (401, 403, 404, 429)


def read_image(path: str | None) -> bytes | None:
    if not path:
        return None
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError as exc:
        log.warning("poster file unreadable, posting without it: %s", exc)
        return None


class Adapter:
    name = "base"
    title = "Base"
    required_secrets: tuple[str, ...] = ()
    optional_secrets: tuple[str, ...] = ()
    needs_video = False  # True: posts the short vertical video (YouTube Shorts, Instagram Reels)

    def __init__(
        self,
        cfg: Config,
        session: requests.Session | None = None,
        dry_run: bool = False,
        sleep: SleepFn = time.sleep,
    ):
        self.cfg = cfg
        self.session = session or make_session()
        self.dry_run = dry_run
        self.sleep = sleep
        self.slot: int = 1

    # ------------------------------------------------------------ enablement

    @property
    def settings(self) -> dict[str, Any]:
        return self.cfg.platform(self.name)

    def flag(self) -> bool:
        return bool(self.settings.get("enabled", False))

    def missing_secrets(self) -> list[str]:
        return [name for name in self.required_secrets if not env(name)]

    def enabled(self) -> bool:
        return self.flag() and not self.missing_secrets()

    def skip_reason(self) -> str:
        if not self.flag():
            return "disabled in config.yaml"
        missing = self.missing_secrets()
        if missing:
            return "missing secret(s): " + ", ".join(missing)
        return ""

    def char_limit(self) -> int:
        return int(self.settings.get("max_chars", 1000))

    def wants_poster(self) -> bool:
        return bool(self.settings.get("attach_poster", False))

    def text_limit(self, with_poster: bool) -> int:
        """Character budget for the post text (some platforms allow less text when an image is attached)."""
        return self.char_limit()

    # ------------------------------------------------------------ http

    def http(self, method: str, url: str, *, idempotent: bool = False, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self.cfg.get("http.timeout", 20))
        return request_with_retry(
            self.session,
            method,
            url,
            max_attempts=int(self.cfg.get("http.max_attempts", 3)),
            backoff=float(self.cfg.get("http.backoff_base", 1.0)),
            max_wait=float(self.cfg.get("http.max_retry_wait", 120)),
            sleep=self.sleep,
            idempotent=idempotent,
            **kwargs,
        )

    def fail_for(self, resp: requests.Response, action: str) -> PublishError:
        status = resp.status_code
        if status in (401, 403):
            message = f"token expired or lacks permission: see README section for {self.title}"
        else:
            message = f"{action} failed: HTTP {status}"
        return PublishError(f"{message} ({short_body(resp)})", status)

    # ------------------------------------------------------------ publishing

    def payload_preview(self, post: Post) -> dict[str, Any]:
        return {"text": post.text}

    def _publish(self, post: Post) -> str | None:
        raise NotImplementedError

    def publish(self, post: Post) -> Result:
        if self.dry_run:
            preview = json.dumps(self.payload_preview(post), ensure_ascii=False, indent=2)
            log.info("[dry-run] %s payload (%s):\n%s", self.name, post.origin, preview)
            return Result(self.name, "dry_run")
        try:
            post_id = self._publish(post)
            log.info("%s: posted (id=%s)", self.name, post_id)
            return Result(self.name, "ok", post_id=post_id)
        except PublishError as exc:
            return Result(self.name, "failed", error=redact(exc))
        except requests.RequestException as exc:
            return Result(self.name, "failed", error=redact(f"network error: {exc}"))
        except Exception as exc:  # one platform must never break the others
            return Result(self.name, "failed", error=redact(f"unexpected error: {exc!r}"))

    def check_credentials(self) -> tuple[bool, str]:
        return False, "no check available"
