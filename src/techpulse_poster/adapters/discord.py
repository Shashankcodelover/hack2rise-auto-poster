"""Discord via channel webhook (no app approval needed). The poster is uploaded as an attachment."""

from __future__ import annotations

import json
from typing import Any

import requests

from ..config import env
from ..models import Post
from .base import Adapter, PublishError, image_rejected, log, read_image, safe_json, short_body, split_message


class DiscordAdapter(Adapter):
    name = "discord"
    title = "Discord"
    required_secrets = ("DISCORD_WEBHOOK_URL",)

    def _url(self) -> str:
        url = env("DISCORD_WEBHOOK_URL") or ""
        return url + ("&" if "?" in url else "?") + "wait=true"

    def _payload(self, content: str) -> dict[str, Any]:
        return {
            "content": content,
            "username": self.settings.get("username", "TechPulse"),
            "allowed_mentions": {"parse": []},  # source text can never ping @everyone
        }

    def char_limit(self) -> int:
        return min(2000, int(self.settings.get("max_chars", 2000)))

    def payload_preview(self, post: Post) -> dict[str, Any]:
        chunks = split_message(post.text, self.char_limit())
        return {
            "url": "<DISCORD_WEBHOOK_URL>?wait=true",
            "messages": [self._payload(c) for c in chunks],
            "poster_attached": post.image_path,
        }

    def _send(self, content: str, image: bytes | None) -> requests.Response:
        if image is None:
            return self.http("POST", self._url(), json=self._payload(content))
        return self.http(
            "POST",
            self._url(),
            data={"payload_json": json.dumps(self._payload(content))},
            files={"files[0]": ("poster.jpg", image, "image/jpeg")},
        )

    def _publish(self, post: Post) -> str | None:
        ids: list[str] = []
        image = read_image(post.image_path)
        for index, chunk in enumerate(split_message(post.text, self.char_limit())):
            resp = self._send(chunk, image if index == 0 else None)
            if index == 0 and image is not None and image_rejected(resp):
                log.warning("discord: poster refused (%s), sending text only", short_body(resp, 120))
                resp = self._send(chunk, None)
            if not resp.ok:
                if ids:  # part already visible: report ok so it is never re-posted
                    log.warning("discord: chunk %d failed after first chunk posted: %s", index + 1, short_body(resp))
                    break
                if resp.status_code == 404:
                    raise PublishError(
                        "Discord webhook not found: it was deleted or the URL is wrong (README: Discord)", 404
                    )
                raise self.fail_for(resp, "Discord webhook")
            ids.append(str(safe_json(resp).get("id") or ""))
        return (ids[0] or None) if ids else None

    def check_credentials(self) -> tuple[bool, str]:
        resp = self.session.get(env("DISCORD_WEBHOOK_URL") or "", timeout=15)
        if resp.status_code == 200:
            return True, f"webhook '{safe_json(resp).get('name', '?')}'"
        if resp.status_code == 404:
            return False, "webhook not found (deleted or wrong URL)"
        return False, f"HTTP {resp.status_code}"
