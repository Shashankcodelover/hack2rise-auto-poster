"""Instagram Reels: resumable video upload straight to Meta -> poll -> publish.

The MP4 goes to rupload.facebook.com with the access token, so (unlike the image post) it needs no public
URL and nothing is committed to the repository. Uses the same IG_USER_ID / IG_ACCESS_TOKEN as the image
post; the token needs instagram_content_publish (already needed for images).
"""

from __future__ import annotations

import os
from typing import Any

import requests

from ..config import env
from ..models import Post
from .base import PublishError, safe_json, short_body
from .instagram import PPA_HINT, InstagramAdapter

VIDEO_HINT = (
    "Instagram could not process the video: Reels need an MP4 (H.264 video, AAC audio) between 3 s and 15 min, "
    "under 300 MB; the bot's videos meet this, so try again or check the Actions log"
)


class InstagramReelsAdapter(InstagramAdapter):
    name = "instagram_reels"
    title = "Instagram Reels"
    needs_video = True

    def base_url(self) -> str:
        """Same host and API version as the image post (the instagram: section and IG_API_* secrets)."""
        shared = self.cfg.platform("instagram")
        host = (env("IG_API_HOST") or self.settings.get("api_host") or shared.get("api_host", "graph.facebook.com"))
        host = str(host).strip("/").removeprefix("https://").removeprefix("http://")
        version = env("IG_API_VERSION") or self.settings.get("api_version") or shared.get("api_version", "v25.0")
        return f"https://{host}/{version}"

    def wants_poster(self) -> bool:
        return False

    def payload_preview(self, post: Post) -> dict[str, Any]:
        return {
            "step1": {"url": f"{self.base_url()}/<IG_USER_ID>/media", "media_type": "REELS",
                      "upload_type": "resumable", "caption": post.text, "share_to_feed": self._share_to_feed()},
            "step2": "POST the MP4 to the rupload.facebook.com URI from step 1",
            "step3": "poll status_code until FINISHED, then media_publish",
            "video_file": post.video_path,
        }

    def _share_to_feed(self) -> str:
        return "true" if self.settings.get("share_to_feed", True) else "false"

    def _publish(self, post: Post) -> str | None:
        path = post.video_path
        if not path or not os.path.isfile(path):
            raise PublishError("no video file to upload")
        size = os.path.getsize(path)
        base, user, token = self.base_url(), env("IG_USER_ID") or "", env("IG_ACCESS_TOKEN") or ""
        data = {
            "media_type": "REELS",
            "upload_type": "resumable",
            "caption": post.text,
            "share_to_feed": self._share_to_feed(),
            "access_token": token,
        }
        if post.cover_ms:
            data["thumb_offset"] = str(post.cover_ms)
        created = self.http("POST", f"{base}/{user}/media", idempotent=True, data=data)  # containers expire unused
        if not created.ok:
            raise self._error(created, "create Reels container")
        info = safe_json(created)
        container = str(info.get("id") or "")
        if not container:
            raise PublishError(f"Instagram returned no container id ({short_body(created)})")
        version = base.rsplit("/", 1)[-1]
        upload_url = str(info.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{version}/{container}")
        with open(path, "rb") as handle:
            video = handle.read()
        # Re-sending the whole file to the same container from offset 0 is allowed, so a retry is safe.
        uploaded = self.http(
            "POST", upload_url, idempotent=True,
            headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)},
            data=video, timeout=(20, float(self.settings.get("upload_timeout", 600))),
        )
        if not uploaded.ok:
            raise self._error(uploaded, "Reels upload")
        result = safe_json(uploaded)
        if result.get("success") is False:
            raise PublishError(f"Instagram did not accept the video upload ({short_body(uploaded)})")
        return self._wait_and_publish(base, user, token, container, VIDEO_HINT)

    def _error(self, resp: requests.Response, action: str) -> PublishError:
        if "publishing authorization" in resp.text.lower():
            return PublishError(f"{PPA_HINT} ({short_body(resp)})", resp.status_code)
        return self.fail_for(resp, f"Instagram {action}")
