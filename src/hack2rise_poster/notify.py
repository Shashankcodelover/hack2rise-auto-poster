"""Owner alerts on Telegram (failures, token expiry). Never raises; secrets always redacted."""

from __future__ import annotations

import html
import logging
import os
import time

import requests

from .adapters.base import SleepFn, make_session
from .adapters.telegram import TelegramClient
from .config import Config, env, redact

log = logging.getLogger("hack2rise_poster")


def annotate(level: str, message: str) -> None:
    """Show a message on the GitHub Actions run page (level: warning or error). Does nothing elsewhere."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        text = redact(message).replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::{level}::{text}", flush=True)


class Notifier:
    def __init__(
        self,
        cfg: Config,
        session: requests.Session | None = None,
        dry_run: bool = False,
        sleep: SleepFn = time.sleep,
    ):
        self.cfg = cfg
        self.dry_run = dry_run
        token, self.chat_id = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_OWNER_CHAT_ID")
        self.client = (
            TelegramClient(
                token,
                session or make_session(),
                max_attempts=int(cfg.get("http.max_attempts", 3)),
                backoff=float(cfg.get("http.backoff_base", 1.0)),
                max_wait=float(cfg.get("http.max_retry_wait", 60)),
                sleep=sleep,
            )
            if token and self.chat_id
            else None
        )
        self.sent: list[str] = []

    def send(self, text_html: str) -> bool:
        text_html = redact(text_html)
        if self.dry_run:
            log.info("[dry-run] owner alert: %s", text_html)
            return False
        if not self.client or not self.chat_id:
            log.warning("owner alert not sent (set TELEGRAM_BOT_TOKEN + TELEGRAM_OWNER_CHAT_ID): %s", text_html)
            return False
        try:
            self.client.send_message(self.chat_id, text_html, disable_preview=True)
            self.sent.append(text_html)
            return True
        except Exception as exc:
            log.error("owner alert failed: %s", redact(exc))
            return False

    def platform_failed(self, platform: str, item_title: str, error: str) -> bool:
        return self.send(
            f"❌ <b>{html.escape(platform)}</b> failed\n"
            f"Item: {html.escape(item_title)}\n"
            f"Error: {html.escape(redact(error))[:600]}"
        )
