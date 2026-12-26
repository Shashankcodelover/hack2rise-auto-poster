"""Instagram Graph API content publishing: container -> poll -> publish (image posts only)."""

from __future__ import annotations

from typing import Any

import requests

from ..config import env
from ..models import Post
from .base import Adapter, PublishError, log, safe_json, short_body

PPA_HINT = (
    "Instagram refused publishing: complete Page Publishing Authorization (PPA) for the Facebook Page "
    "linked to this Instagram account (Meta Business Suite / Page settings), then run again"
)
FETCH_HINT = (
    "Instagram could not download the image: the repository must be public and the card must be committed "
    "(check CARD_BASE_URL and open the image link in a private browser window)"
)
FETCH_MARKERS = ("could not be fetched", "media type", "2207052", "9004", "image url", "download")


class InstagramAdapter(Adapter):
    name = "instagram"
    title = "Instagram"
    required_secrets = ("IG_USER_ID", "IG_ACCESS_TOKEN")
    optional_secrets = ("IG_API_HOST", "IG_API_VERSION")

    def base_url(self) -> str:
        host = (env("IG_API_HOST") or self.settings.get("api_host", "graph.facebook.com")).strip("/")
        host = host.removeprefix("https://").removeprefix("http://")
        version = env("IG_API_VERSION") or self.settings.get("api_version", "v25.0")
        return f"https://{host}/{version}"

    def char_limit(self) -> int:
        return min(2200, int(self.settings.get("max_chars", 2200)))

    def _error(self, resp: requests.Response, action: str) -> PublishError:
        text = resp.text.lower()
        if "publishing authorization" in text:
            return PublishError(f"{PPA_HINT} ({short_body(resp)})", resp.status_code)
        if resp.status_code not in (401, 403) and any(marker in text for marker in FETCH_MARKERS):
            return PublishError(f"{FETCH_HINT} ({short_body(resp)})", resp.status_code)
        return self.fail_for(resp, f"Instagram {action}")

    def payload_preview(self, post: Post) -> dict[str, Any]:
        return {
            "step1": {"url": f"{self.base_url()}/<IG_USER_ID>/media", "image_url": post.image_url,
                      "caption": post.text},
            "step2": "poll status_code until FINISHED",
            "step3": {"url": f"{self.base_url()}/<IG_USER_ID>/media_publish"},
            "card_file": post.image_path,
        }

    def _status(self, base: str, container: str, token: str) -> dict[str, Any]:
        resp = self.http(
            "GET", f"{base}/{container}", idempotent=True,
            params={"fields": "status_code,status", "access_token": token},
        )
        if not resp.ok:
            raise self._error(resp, "container status")
        return safe_json(resp)

    def _publish(self, post: Post) -> str | None:
        if not post.image_url:
            raise PublishError("no public image URL for the Instagram card")
        base, user, token = self.base_url(), env("IG_USER_ID") or "", env("IG_ACCESS_TOKEN") or ""
        created = self.http(  # an unpublished container is harmless (it expires), so a retry is safe
            "POST", f"{base}/{user}/media", idempotent=True,
            data={"image_url": post.image_url, "caption": post.text, "access_token": token},
        )
        if not created.ok:
            raise self._error(created, "create media container")
        container = safe_json(created).get("id")
        if not container:
            raise PublishError(f"Instagram returned no container id ({short_body(created)})")

        return self._wait_and_publish(
            base, user, token, str(container),
            f"{FETCH_HINT}; the image must be a public JPEG under 8 MB with an aspect ratio between 4:5 and 1.91:1",
        )

    def _wait_and_publish(self, base: str, user: str, token: str, container: str, error_hint: str) -> str:
        """Poll the container until Instagram has processed it, then publish it (exactly once)."""
        timeout = float(self.settings.get("poll_timeout", 60))
        interval = float(self.settings.get("poll_interval", 2))
        waited = 0.0
        while True:
            info = self._status(base, container, token)
            code = info.get("status_code")
            if code == "FINISHED":
                break
            if code == "PUBLISHED":  # published by an earlier attempt
                return str(container)
            if code in ("ERROR", "EXPIRED"):
                detail = info.get("status") or ""
                raise PublishError(f"Instagram container {code} {detail}: {error_hint}")
            if waited >= timeout:
                raise PublishError(f"Instagram container not ready after {int(timeout)} s (status {code})")
            self.sleep(interval)
            waited += interval

        try:  # a container can be published only once, so retrying media_publish never double-posts
            published = self.http(
                "POST", f"{base}/{user}/media_publish", idempotent=True,
                data={"creation_id": container, "access_token": token},
            )
        except requests.RequestException as exc:
            published = None
            log.warning("instagram: media_publish network error (%s), checking whether it went out", exc)
        if published is not None and published.ok:
            return safe_json(published).get("id") or str(container)
        try:
            if self._status(base, container, token).get("status_code") == "PUBLISHED":
                return str(container)
        except (PublishError, requests.RequestException):
            pass
        if published is None:
            raise PublishError("Instagram media_publish failed with a network error and the post is not live")
        raise self._error(published, "media_publish")

    def check_credentials(self) -> tuple[bool, str]:
        base, user, token = self.base_url(), env("IG_USER_ID"), env("IG_ACCESS_TOKEN")
        resp = self.http(
            "GET", f"{base}/{user}", idempotent=True,
            params={"fields": "id,username", "access_token": token}, timeout=15,
        )
        if not resp.ok:
            if resp.status_code in (400, 401, 403):
                return False, f"token or IG_USER_ID rejected: HTTP {resp.status_code} ({short_body(resp)})"
            return False, f"profile lookup failed: HTTP {resp.status_code} ({short_body(resp)})"
        message = f"@{safe_json(resp).get('username', '?')}"
        try:
            quota = self.http(
                "GET", f"{base}/{user}/content_publishing_limit", idempotent=True,
                params={"fields": "quota_usage,config", "access_token": token}, timeout=15,
            )
            rows = safe_json(quota).get("data") or [{}]
            usage = rows[0].get("quota_usage")
            total = (rows[0].get("config") or {}).get("quota_total")
            if usage is not None:
                message += f"; posts in the last 24 h: {usage}/{total or '?'}"
        except (requests.RequestException, AttributeError, IndexError, TypeError):
            pass
        return True, message
