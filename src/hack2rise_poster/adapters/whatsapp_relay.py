"""WhatsApp Group/Channel relay.

There is no official, free posting API for WhatsApp Groups or Channels, and unofficial libraries risk
account bans and malware. So the ready-to-send text (and the poster, when there is one) goes to the
owner's Telegram with a wa.me share button: one tap opens WhatsApp pre-filled, the owner picks the group.
"""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import quote

from ..config import env
from ..models import Post
from .base import Adapter, PublishError, log, read_image
from .telegram import TelegramClient


def share_link(text: str) -> str:
    return "https://wa.me/?text=" + quote(text, safe="")


class WhatsAppRelayAdapter(Adapter):
    name = "whatsapp"
    title = "WhatsApp relay"
    required_secrets = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_CHAT_ID")

    def relay_message(self, post: Post, with_link: bool = False) -> str:
        label = self.cfg.slot_label(self.slot)
        lines = [
            f"<b>📲 WhatsApp ready</b> · slot {self.slot} ({html.escape(label)})",
            "Tap <b>Open in WhatsApp</b>, pick your group, send. "
            "For your Channel: copy the text below and paste it.",
        ]
        if post.image_path:
            lines.append("The poster is in the message above: forward it or save it to attach.")
        if with_link:
            lines.append(f'<a href="{html.escape(share_link(post.text))}">Open in WhatsApp</a>')
        lines += ["", f"<pre>{html.escape(post.text, quote=False)}</pre>"]
        return "\n".join(lines)

    @staticmethod
    def keyboard(post: Post) -> dict[str, Any]:
        return {"inline_keyboard": [[{"text": "📲 Open in WhatsApp", "url": share_link(post.text)}]]}

    def payload_preview(self, post: Post) -> dict[str, Any]:
        return {
            "chat_id": "<TELEGRAM_OWNER_CHAT_ID>",
            "poster_photo_first": post.image_path,
            "text": self.relay_message(post),
            "parse_mode": "HTML",
            "wa_me_link": share_link(post.text),
        }

    def _publish(self, post: Post) -> str | None:
        client = TelegramClient(
            env("TELEGRAM_BOT_TOKEN") or "",
            self.session,
            max_attempts=int(self.cfg.get("http.max_attempts", 3)),
            backoff=float(self.cfg.get("http.backoff_base", 1.0)),
            max_wait=float(self.cfg.get("http.max_retry_wait", 60)),
            sleep=self.sleep,
        )
        owner = env("TELEGRAM_OWNER_CHAT_ID") or ""
        image = read_image(post.image_path)
        if image is not None:
            try:  # the poster is a convenience: its failure never blocks the text
                client.send_photo(owner, image, "🖼 Poster for WhatsApp: forward or save it", parse_mode=None)
            except Exception as exc:
                log.warning("whatsapp relay: poster not sent (%s); continuing with text", exc)
                post.image_path = None
        try:
            return client.send_message(
                owner, self.relay_message(post), disable_preview=True, reply_markup=self.keyboard(post)
            )
        except PublishError as exc:
            if "button" not in str(exc).lower():
                raise
        # very long share links can be refused as a button: fall back to an inline link, then to text only
        try:
            return client.send_message(owner, self.relay_message(post, with_link=True), disable_preview=True)
        except PublishError as exc:
            if exc.status != 400:
                raise
            return client.send_message(owner, self.relay_message(post), disable_preview=True)

    def check_credentials(self) -> tuple[bool, str]:
        client = TelegramClient(env("TELEGRAM_BOT_TOKEN") or "", self.session, max_attempts=1)
        chat = client.call("getChat", {"chat_id": env("TELEGRAM_OWNER_CHAT_ID")})
        return True, f"owner chat reachable ({chat.get('first_name') or chat.get('username') or 'ok'})"
