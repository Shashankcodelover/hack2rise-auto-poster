"""Mastodon statuses API, with the poster uploaded through /api/v2/media.

Every status carries an Idempotency-Key, so a retried request never double-posts.
"""

from __future__ import annotations

import re
from typing import Any

import requests

from ..config import env
from ..models import Post
from .base import Adapter, PublishError, image_rejected, log, read_image, safe_json, short_body


def normalize_instance(value: str) -> str:
    """'mastodon.social', 'https://mastodon.social/@me' and '@me@mastodon.social' all become the host."""
    value = re.sub(r"^https?://", "", value.strip(), flags=re.IGNORECASE)
    value = value.split("/", 1)[0]
    if "@" in value:
        value = value.rsplit("@", 1)[1]
    return value.lower().rstrip(".")


class MastodonAdapter(Adapter):
    name = "mastodon"
    title = "Mastodon"
    required_secrets = ("MASTODON_INSTANCE", "MASTODON_ACCESS_TOKEN")

    _limit: int | None = None

    def base_url(self) -> str:
        return f"https://{normalize_instance(env('MASTODON_INSTANCE') or '')}"

    def char_limit(self) -> int:
        default = int(self.settings.get("max_chars", 500))
        if self.dry_run or not self.enabled():
            return default
        if self._limit is None:
            try:
                resp = self.session.get(f"{self.base_url()}/api/v2/instance", timeout=10)
                self._limit = int(resp.json()["configuration"]["statuses"]["max_characters"])
            except Exception:
                self._limit = default
        return self._limit

    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {env('MASTODON_ACCESS_TOKEN') or ''}"}

    def headers(self, post: Post, suffix: str = "") -> dict[str, str]:
        return {**self.auth(), "Idempotency-Key": f"{post.source_item_id}{suffix}"}

    def payload_preview(self, post: Post) -> dict[str, Any]:
        preview: dict[str, Any] = {"url": "https://<MASTODON_INSTANCE>/api/v1/statuses", "status": post.text,
                                   "Idempotency-Key": post.source_item_id}
        if post.image_path:
            preview["poster"] = post.image_path
            preview["media_ids[]"] = ["<uploaded at run time>"]
        return preview

    def upload_media(self, post: Post, data: bytes) -> str:
        """Upload, then wait until the server has processed it (a status cannot attach unprocessed media)."""
        resp = self.http(
            "POST",
            f"{self.base_url()}/api/v2/media",
            idempotent=True,  # unattached media is cleaned up by the server
            headers=self.auth(),
            data={"description": str(post.meta.get("title") or "Hack2Rise poster")[:1500]},
            files={"file": ("poster.jpg", data, "image/jpeg")},
            timeout=max(float(self.cfg.get("http.timeout", 20)), 60),
        )
        if not resp.ok:
            raise self.fail_for(resp, "Mastodon media upload")
        media = safe_json(resp)
        media_id = media.get("id")
        if not media_id:
            raise PublishError("Mastodon media upload returned no id")
        if resp.status_code == 200 and media.get("url"):
            return str(media_id)
        timeout = float(self.settings.get("media_timeout", 30))
        interval = float(self.settings.get("poll_interval", 2))
        waited = 0.0
        while waited < timeout:
            self.sleep(interval)
            waited += interval
            check = self.http("GET", f"{self.base_url()}/api/v1/media/{media_id}", idempotent=True,
                              headers=self.auth())
            if check.status_code == 200 and safe_json(check).get("url"):
                return str(media_id)
            if check.status_code not in (200, 206):
                raise self.fail_for(check, "Mastodon media status")
        raise PublishError(f"Mastodon media still processing after {int(timeout)} s")

    def _status(self, post: Post, media_id: str | None, suffix: str = "") -> requests.Response:
        data: dict[str, Any] = {"status": post.text}
        if media_id:
            data["media_ids[]"] = [media_id]
        return self.http(
            "POST",
            f"{self.base_url()}/api/v1/statuses",
            idempotent=True,  # the Idempotency-Key makes a resend return the first status
            headers=self.headers(post, suffix),
            data=data,
        )

    def _publish(self, post: Post) -> str | None:
        media_id: str | None = None
        data = read_image(post.image_path)
        if data is not None:
            try:
                media_id = self.upload_media(post, data)
            except (PublishError, requests.RequestException) as exc:
                log.warning("mastodon: poster upload failed (%s), posting text only", exc)
        resp = self._status(post, media_id)
        if media_id and image_rejected(resp):
            log.warning("mastodon: status with poster refused (%s), posting text only", short_body(resp))
            resp = self._status(post, None, "-noimg")  # new key: the first one is bound to the refused request
        if not resp.ok:
            raise self.fail_for(resp, "Mastodon status")
        status_id = safe_json(resp).get("id")
        return str(status_id) if status_id is not None else None

    def check_credentials(self) -> tuple[bool, str]:
        resp = self.http("GET", f"{self.base_url()}/api/v1/apps/verify_credentials", idempotent=True,
                         headers=self.auth(), timeout=15)
        if not resp.ok:
            if resp.status_code in (401, 403):
                return False, f"token rejected by {self.base_url()} (HTTP {resp.status_code})"
            return False, f"verify_credentials failed: HTTP {resp.status_code} ({short_body(resp)})"
        app = safe_json(resp)
        scopes = app.get("scopes")
        if isinstance(scopes, list):
            missing = [s for s in ("write:statuses", "write:media") if s not in scopes and "write" not in scopes]
            if missing:
                return False, f"token is missing scope(s): {', '.join(missing)} (create a new token with them)"
        return True, f"app '{app.get('name', '?')}' on {normalize_instance(env('MASTODON_INSTANCE') or '')}"
