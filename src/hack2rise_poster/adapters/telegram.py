"""Telegram Bot API: channel posts (photo + caption when there is a poster), plus the client used for
owner alerts and the WhatsApp relay."""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any

import requests

from ..config import env
from ..models import Post
from .base import Adapter, PublishError, SleepFn, log, read_image, request_with_retry, split_message

API_BASE = "https://api.telegram.org"
CAPTION_LIMIT = 1024


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


class TelegramClient:
    def __init__(
        self,
        token: str,
        session: requests.Session,
        *,
        max_attempts: int = 3,
        backoff: float = 1.0,
        timeout: float = 20,
        max_wait: float = 60,
        sleep: SleepFn = time.sleep,
    ):
        self.token = token
        self.session = session
        self.max_attempts = max_attempts
        self.backoff = backoff
        self.timeout = timeout
        self.max_wait = max_wait
        self.sleep = sleep

    def call(self, method: str, payload: dict[str, Any] | None = None, files: dict[str, Any] | None = None) -> Any:
        kwargs: dict[str, Any] = {"timeout": self.timeout if not files else max(self.timeout, 60)}
        if files:  # multipart: every field must be a string
            kwargs["data"] = {
                k: (json.dumps(v) if isinstance(v, dict | list | bool) else str(v)) for k, v in (payload or {}).items()
            }
            kwargs["files"] = files
        else:
            kwargs["json"] = payload or {}
        resp = request_with_retry(
            self.session,
            "POST",
            f"{API_BASE}/bot{self.token}/{method}",
            max_attempts=self.max_attempts,
            backoff=self.backoff,
            max_wait=self.max_wait,
            sleep=self.sleep,
            **kwargs,
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.ok and not data:  # 2xx with an unreadable body: Telegram accepted it
            return {}
        description = data.get("description") or " ".join(resp.text.split())[:200]
        if resp.status_code == 401:
            raise PublishError(f"token expired or lacks permission: see README section for Telegram ({description})",
                               401)
        if resp.status_code == 403:
            raise PublishError(
                f"token expired or lacks permission: see README section for Telegram ({description}; the bot must be "
                "a channel admin with 'Post Messages', and you must have sent /start to the bot)",
                403,
            )
        if not resp.ok or not data.get("ok"):
            hint = " (check the chat id; for channels use @name or -100...)" if "chat not found" in description else ""
            raise PublishError(f"Telegram {method} failed: HTTP {resp.status_code} {description}{hint}",
                               resp.status_code)
        return data.get("result")

    def _with_plain_fallback(self, method: str, payload: dict[str, Any], text_key: str, files=None) -> Any:
        try:
            return self.call(method, payload, files)
        except PublishError as exc:
            if not (payload.get("parse_mode") and "parse entities" in str(exc).lower()):
                raise
            payload = {k: v for k, v in payload.items() if k != "parse_mode"}  # malformed HTML: send plain
            payload[text_key] = strip_html(payload[text_key])
            return self.call(method, payload, files)

    @staticmethod
    def _message_id(result: Any) -> str | None:
        if isinstance(result, dict) and result.get("message_id") is not None:
            return str(result["message_id"])
        return None

    def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        disable_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> str | None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        payload["disable_web_page_preview"] = disable_preview
        payload["link_preview_options"] = {"is_disabled": disable_preview}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._message_id(self._with_plain_fallback("sendMessage", payload, "text"))

    def send_photo(
        self, chat_id: str, photo: bytes, caption: str = "", *, parse_mode: str | None = "HTML"
    ) -> str | None:
        payload: dict[str, Any] = {"chat_id": chat_id, "caption": caption}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        files = {"photo": ("poster.jpg", photo, "image/jpeg")}
        return self._message_id(self._with_plain_fallback("sendPhoto", payload, "caption", files))


class TelegramAdapter(Adapter):
    name = "telegram"
    title = "Telegram"
    required_secrets = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID")

    def client(self) -> TelegramClient:
        return TelegramClient(
            env("TELEGRAM_BOT_TOKEN") or "",
            self.session,
            max_attempts=int(self.cfg.get("http.max_attempts", 3)),
            backoff=float(self.cfg.get("http.backoff_base", 1.0)),
            timeout=float(self.cfg.get("http.timeout", 20)),
            max_wait=float(self.cfg.get("http.max_retry_wait", 60)),
            sleep=self.sleep,
        )

    def char_limit(self) -> int:
        return min(4096, int(self.settings.get("max_chars", 4096)))

    def text_limit(self, with_poster: bool) -> int:
        if with_poster and self.wants_poster():
            return min(self.char_limit(), int(self.settings.get("caption_limit", CAPTION_LIMIT)), CAPTION_LIMIT)
        return self.char_limit()

    def _payload(self, text: str) -> dict[str, Any]:
        return {
            "chat_id": env("TELEGRAM_CHANNEL_ID") or "<TELEGRAM_CHANNEL_ID>",
            "text": text,
            "parse_mode": self.settings.get("parse_mode", "HTML"),
            "disable_web_page_preview": bool(self.settings.get("disable_web_page_preview", False)),
        }

    def payload_preview(self, post: Post) -> dict[str, Any]:
        if post.image_path and len(post.text) <= CAPTION_LIMIT:
            return {"method": "sendPhoto", "poster": post.image_path, "caption": post.text}
        return {"method": "sendMessage", "messages": [self._payload(c) for c in split_message(post.text, 4096)]}

    def _publish(self, post: Post) -> str | None:
        client = self.client()
        channel = env("TELEGRAM_CHANNEL_ID") or ""
        parse_mode = self.settings.get("parse_mode", "HTML")
        image = read_image(post.image_path)
        if image is not None and len(post.text) <= CAPTION_LIMIT:
            try:
                return client.send_photo(channel, image, post.text, parse_mode=parse_mode)
            except PublishError as exc:
                if exc.status is None or not (400 <= exc.status < 500) or exc.status in (401, 403, 429):
                    raise
                log.warning("telegram: poster refused (%s), sending text only", exc)
        first: str | None = None
        for chunk in split_message(post.text, 4096):
            payload = self._payload(chunk)
            message_id = client.send_message(
                payload["chat_id"],
                chunk,
                parse_mode=payload["parse_mode"],
                disable_preview=payload["disable_web_page_preview"],
            )
            first = first or message_id
        return first

    def check_credentials(self) -> tuple[bool, str]:
        client = self.client()
        me = client.call("getMe")
        channel = env("TELEGRAM_CHANNEL_ID")
        chat = client.call("getChat", {"chat_id": channel})
        name = chat.get("title") or chat.get("username") or channel
        member = client.call("getChatMember", {"chat_id": channel, "user_id": me.get("id")})
        status = member.get("status")
        if chat.get("type") == "channel":
            if status == "creator" or (status == "administrator" and member.get("can_post_messages")):
                return True, f"bot @{me.get('username')} can post in '{name}'"
            return False, f"bot @{me.get('username')} is not an admin with 'Post Messages' in '{name}'"
        if status in ("left", "kicked"):
            return False, f"bot @{me.get('username')} is not a member of '{name}'"
        return True, f"bot @{me.get('username')} -> '{name}'"
