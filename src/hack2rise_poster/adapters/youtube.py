"""YouTube Shorts: OAuth refresh token -> resumable upload of the vertical MP4 (YouTube Data API v3).

A Short is an ordinary upload that is vertical (or square) and at most 3 minutes long; the bot's videos are
1080x1920 and 15 s, and "#Shorts" is added to the description. The upload is resumable: after a dropped
connection the bot asks YouTube how many bytes arrived and continues from there, so a video is never
uploaded twice and a flaky network does not lose the post.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import requests

from ..config import env
from ..models import Post
from .base import Adapter, PublishError, log, safe_json, short_body

TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a secret
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
API_URL = "https://www.googleapis.com/youtube/v3"
SCOPES = ("https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly")
PRIVACY = ("public", "unlisted", "private")
AUTH_HINT = "run `python -m hack2rise_poster youtube-auth` on your computer and save the new YT_REFRESH_TOKEN"
TESTING_HINT = (
    "if your Google Cloud OAuth consent screen is in 'Testing', refresh tokens stop working after 7 days: "
    "set its publishing status to 'In production' (no review is needed for your own channel), then " + AUTH_HINT
)
UNAUDITED = (
    "uploaded as private: Google keeps uploads private until your API project passes the free YouTube API audit "
    "(README, YouTube Shorts section); meanwhile make it public in YouTube Studio"
)


def _reason(resp: requests.Response) -> str:
    """The machine reason in a Google API error (quotaExceeded, uploadLimitExceeded, invalid_grant, ...)."""
    data = safe_json(resp)
    error = data.get("error")
    if isinstance(error, str):  # OAuth endpoint: {"error": "invalid_grant", "error_description": ...}
        return error
    if isinstance(error, dict):
        for detail in error.get("errors") or []:
            if isinstance(detail, dict) and detail.get("reason"):
                return str(detail["reason"])
        return str(error.get("status") or "")
    return ""


class YouTubeAdapter(Adapter):
    name = "youtube"
    title = "YouTube Shorts"
    required_secrets = ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")
    needs_video = True

    def char_limit(self) -> int:  # the description (YouTube allows 5000 bytes; Shorts viewers read the top)
        return min(4500, int(self.settings.get("max_chars", 1500)))

    def privacy(self) -> str:
        value = str(self.settings.get("privacy", "public")).strip().lower()
        return value if value in PRIVACY else "public"

    def body(self, post: Post) -> dict[str, Any]:
        language = str(self.settings.get("language", "en") or "en")
        return {
            "snippet": {
                "title": post.video_title,
                "description": post.text,
                "tags": post.video_tags,
                "categoryId": str(self.settings.get("category_id", "28")),
                "defaultLanguage": language,
                "defaultAudioLanguage": language,
            },
            "status": {
                "privacyStatus": self.privacy(),
                "selfDeclaredMadeForKids": bool(self.settings.get("made_for_kids", False)),
                "embeddable": True,
                "license": "youtube",
                # Animated text and the team's own clips are not realistic altered or synthetic media.
                "containsSyntheticMedia": False,
            },
        }

    def payload_preview(self, post: Post) -> dict[str, Any]:
        return {
            "step1": {"url": TOKEN_URL, "grant_type": "refresh_token"},
            "step2": {"url": f"{UPLOAD_URL}?uploadType=resumable&part=snippet,status", "body": self.body(post)},
            "step3": "PUT the MP4 to the upload session (resumes after a dropped connection)",
            "video_file": post.video_path,
        }

    # ------------------------------------------------------------ auth

    def access_token(self) -> str:
        resp = self.http(
            "POST", TOKEN_URL, idempotent=True,
            data={
                "client_id": env("YT_CLIENT_ID") or "",
                "client_secret": env("YT_CLIENT_SECRET") or "",
                "refresh_token": env("YT_REFRESH_TOKEN") or "",
                "grant_type": "refresh_token",
            },
        )
        if not resp.ok:
            reason = _reason(resp)
            if reason == "invalid_grant":
                raise PublishError(f"YT_REFRESH_TOKEN was revoked or has expired: {TESTING_HINT}", resp.status_code)
            if reason in ("invalid_client", "unauthorized_client"):
                raise PublishError("YT_CLIENT_ID / YT_CLIENT_SECRET were rejected: copy them again from Google "
                                   "Cloud -> APIs & Services -> Credentials (OAuth client, type Desktop app)",
                                   resp.status_code)
            raise PublishError(f"Google sign-in failed: HTTP {resp.status_code} ({short_body(resp)})", resp.status_code)
        token = safe_json(resp).get("access_token")
        if not token:
            raise PublishError(f"Google returned no access token ({short_body(resp)})")
        return str(token)

    def _error(self, resp: requests.Response, action: str) -> PublishError:
        reason = _reason(resp)
        status = resp.status_code
        messages = {
            "quotaExceeded": "the YouTube API's free daily quota is used up: it resets at midnight Pacific time "
                             "(early afternoon IST); uploads continue on the next run",
            "uploadLimitExceeded": "YouTube's daily upload limit for this channel is reached: try again tomorrow",
            "youtubeSignupRequired": "this Google account has no YouTube channel yet: create one at youtube.com, "
                                     "then " + AUTH_HINT,
            "insufficientPermissions": f"the token cannot upload videos (missing scope): {AUTH_HINT}",
            "forbidden": f"YouTube refused the upload for this account: {AUTH_HINT}",
            "invalidTitle": "YouTube refused the title (empty, too long or containing < >)",
            "invalidDescription": "YouTube refused the description (too long or containing < >)",
            "invalidTags": "YouTube refused the tags (over 500 characters)",
            "invalidCategoryId": "category_id in config.yaml is not a YouTube category (28 = Science & Technology)",
            "mediaBodyRequired": "the video file was empty",
        }
        if reason in messages:
            return PublishError(f"{messages[reason]} ({short_body(resp)})", status)
        if status == 401:
            return PublishError(f"YouTube rejected the access token: {AUTH_HINT} ({short_body(resp)})", status)
        return PublishError(f"YouTube {action} failed: HTTP {status} ({short_body(resp)})", status)

    # ------------------------------------------------------------ upload

    def _start_session(self, post: Post, token: str, size: int) -> str:
        notify = "true" if self.settings.get("notify_subscribers", True) else "false"
        # Starting a session only reserves an upload URL (no video exists until the bytes arrive): safe to retry.
        resp = self.http(
            "POST", UPLOAD_URL, idempotent=True,
            params={"uploadType": "resumable", "part": "snippet,status", "notifySubscribers": notify},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(size),
                "X-Upload-Content-Type": "video/mp4",
            },
            data=json.dumps(self.body(post), ensure_ascii=False).encode("utf-8"),
        )
        if not resp.ok:
            raise self._error(resp, "upload start")
        location = resp.headers.get("Location")
        if not location:
            raise PublishError(f"YouTube returned no upload URL ({short_body(resp)})")
        return location

    def _put(self, location: str, token: str, path: str, offset: int, size: int) -> requests.Response:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "video/mp4"}
        if offset:
            headers["Content-Range"] = f"bytes {offset}-{size - 1}/{size}"
        timeout = (20, float(self.settings.get("upload_timeout", 600)))
        with open(path, "rb") as handle:
            handle.seek(offset)
            return self.session.put(location, data=handle, headers=headers, timeout=timeout)

    def _uploaded_bytes(self, location: str, token: str, size: int) -> tuple[int | None, requests.Response | None]:
        """Ask the session how far the upload got. (offset, None) to continue; (None, resp) when it is complete."""
        resp = self.session.put(
            location,
            headers={"Authorization": f"Bearer {token}", "Content-Length": "0", "Content-Range": f"bytes */{size}"},
            timeout=30,
        )
        if resp.status_code in (200, 201):
            return None, resp
        if resp.status_code == 308:
            match = re.search(r"bytes=0-(\d+)", resp.headers.get("Range", ""))
            return (int(match.group(1)) + 1 if match else 0), None
        if resp.status_code in (404, 410):
            raise PublishError("the YouTube upload session expired before the video finished uploading; "
                               "the next run tries again", resp.status_code)
        raise self._error(resp, "upload status check")

    def _publish(self, post: Post) -> str | None:
        path = post.video_path
        if not path or not os.path.isfile(path):
            raise PublishError("no video file to upload")
        size = os.path.getsize(path)
        if size == 0:
            raise PublishError("the video file is empty")
        token = self.access_token()
        location = self._start_session(post, token, size)
        offset, tries = 0, 0
        max_tries = int(self.settings.get("upload_attempts", 5))
        while True:
            resp: requests.Response | None
            try:
                resp = self._put(location, token, path, offset, size)
            except requests.RequestException as exc:
                log.warning("youtube: upload interrupted (%s): checking how much arrived", exc)
                resp = None
            if resp is not None and resp.status_code in (200, 201):
                return self._finished(resp)
            if resp is not None and resp.status_code not in (308, 500, 502, 503, 504):
                raise self._error(resp, "upload")
            tries += 1
            if tries >= max_tries:
                raise PublishError(f"the YouTube upload kept failing after {max_tries} attempts; the next run "
                                   "tries again")
            self.sleep(min(30.0, 2.0 ** tries))
            try:
                offset, done = self._uploaded_bytes(location, token, size)
            except requests.RequestException as exc:
                log.warning("youtube: upload status check failed (%s), retrying", exc)
                continue
            if done is not None:
                return self._finished(done)
            log.info("youtube: resuming at byte %d of %d", offset, size)

    def _finished(self, resp: requests.Response) -> str:
        data = safe_json(resp)
        video_id = str(data.get("id") or "")
        if not video_id:
            raise PublishError(f"YouTube finished the upload but returned no video id ({short_body(resp)})")
        status = data.get("status") if isinstance(data.get("status"), dict) else {}
        actual = str(status.get("privacyStatus") or "")
        url = f"https://youtube.com/shorts/{video_id}"
        if self.privacy() != "private" and actual == "private":
            log.warning("youtube: %s", UNAUDITED)
            return f"{url} ({UNAUDITED})"
        return url

    def check_credentials(self) -> tuple[bool, str]:
        try:
            token = self.access_token()
        except PublishError as exc:
            return False, str(exc)
        resp = self.http(
            "GET", f"{API_URL}/channels", idempotent=True, timeout=15,
            params={"part": "snippet", "mine": "true"}, headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code == 403 and _reason(resp) in ("insufficientPermissions", "forbidden"):
            return True, "sign-in works (channel name hidden: the token has upload rights only, which is enough)"
        if not resp.ok:
            return False, str(self._error(resp, "channel lookup"))
        items = safe_json(resp).get("items") or []
        if not items:
            return False, "this Google account has no YouTube channel yet: create one at youtube.com first"
        name = (items[0].get("snippet") or {}).get("title") or "?"
        note = "" if self.privacy() == "private" else "; new API projects upload as private until Google's audit"
        return True, f"channel: {name}; uploads as {self.privacy()}{note}"
