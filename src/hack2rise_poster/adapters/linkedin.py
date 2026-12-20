"""LinkedIn personal profile via the versioned Posts API (w_member_social), with the poster uploaded
through the Images API."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import requests

from ..config import env
from ..models import Post
from ..validate import HASHTAG_RE, TRAILING, URL_RE
from .base import Adapter, PublishError, log, read_image, safe_json, short_body

POSTS_URL = "https://api.linkedin.com/rest/posts"
IMAGES_URL = "https://api.linkedin.com/rest/images?action=initializeUpload"
USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
RESERVED = set("()[]{}<>@#*_~\\|")
AUTO_MONTHS_BACK = (2, 3, 4, 6)  # tried in order when version is "auto"


def auto_version(today: date | None = None, months_back: int = 2) -> str:
    """YYYYMM some months back: already released, and inside LinkedIn's ~1-year support window."""
    today = today or datetime.now(UTC).date()
    year, month = today.year, today.month - months_back
    while month <= 0:
        month += 12
        year -= 1
    return f"{year}{month:02d}"


def _escape_chars(text: str) -> str:
    return "".join("\\" + ch if ch in RESERVED else ch for ch in text)


def _escape_plain(text: str) -> str:
    out: list[str] = []
    pos = 0
    for match in HASHTAG_RE.finditer(text):
        out.append(_escape_chars(text[pos : match.start()]))
        out.append("{hashtag|\\#|" + match.group(1) + "}")
        pos = match.end()
    out.append(_escape_chars(text[pos:]))
    return "".join(out)


def escape_little_text(text: str) -> str:
    """Escape LinkedIn 'little text format' reserved characters, keeping URLs intact and
    turning #Word into hashtag markup. Unescaped characters make LinkedIn truncate posts."""
    out: list[str] = []
    pos = 0
    for match in URL_RE.finditer(text):
        url = match.group(0).rstrip(TRAILING)
        out.append(_escape_plain(text[pos : match.start()]))
        out.append(url)
        pos = match.start() + len(url)
    out.append(_escape_plain(text[pos:]))
    return "".join(out)


def is_version_error(resp: requests.Response) -> bool:
    if resp.status_code == 426:
        return True
    return resp.status_code == 400 and "version" in resp.text.lower()


class LinkedInAdapter(Adapter):
    name = "linkedin"
    title = "LinkedIn"
    required_secrets = ("LINKEDIN_ACCESS_TOKEN",)
    optional_secrets = ("LINKEDIN_PERSON_URN",)

    _working_version: str | None = None

    def version_candidates(self) -> list[str]:
        value = str(self.settings.get("version", "auto")).strip()
        if value.lower() != "auto":
            return [value]
        if self._working_version:
            return [self._working_version]
        return [auto_version(months_back=n) for n in AUTO_MONTHS_BACK]

    def version(self) -> str:
        return self.version_candidates()[0]

    def headers(self, version: str | None = None) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {env('LINKEDIN_ACCESS_TOKEN') or ''}",
            "Content-Type": "application/json",
            "LinkedIn-Version": version or self.version(),
            "X-Restli-Protocol-Version": "2.0.0",
        }

    def versioned_post(self, url: str, body: dict[str, Any]) -> requests.Response:
        """POST, moving to an older LinkedIn-Version when one is refused. A refused version creates
        nothing, so trying the next one can never double-post."""
        candidates = self.version_candidates()
        resp: requests.Response | None = None
        for version in candidates:
            resp = self.http("POST", url, headers=self.headers(version), json=body)
            if not is_version_error(resp):
                if resp.ok:
                    self._working_version = version
                return resp
            log.warning("linkedin: LinkedIn-Version %s refused, trying an older one", version)
        assert resp is not None
        raise PublishError(
            f"LinkedIn rejected LinkedIn-Version {', '.join(candidates)}: set a current YYYYMM in config.yaml "
            f"under platforms.linkedin.version ({short_body(resp)})",
            resp.status_code,
        )

    def author(self) -> str:
        urn = env("LINKEDIN_PERSON_URN")
        if urn:
            return urn if urn.startswith("urn:li:") else f"urn:li:person:{urn}"
        resp = self.http(
            "GET",
            USERINFO_URL,
            idempotent=True,
            headers={"Authorization": f"Bearer {env('LINKEDIN_ACCESS_TOKEN') or ''}"},
        )
        if not resp.ok:
            raise self.fail_for(resp, "LinkedIn userinfo")
        sub = safe_json(resp).get("sub")
        if not sub:
            raise PublishError(
                "LinkedIn userinfo returned no 'sub': add the 'Sign In with LinkedIn using OpenID Connect' product, "
                "or set LINKEDIN_PERSON_URN"
            )
        return f"urn:li:person:{sub}"

    def upload_image(self, author: str, image: bytes) -> str:
        """Images API: initializeUpload, then PUT the bytes. Returns the urn:li:image:... id."""
        resp = self.versioned_post(IMAGES_URL, {"initializeUploadRequest": {"owner": author}})
        if not resp.ok:
            raise self.fail_for(resp, "LinkedIn image initializeUpload")
        value = safe_json(resp).get("value") or {}
        upload_url, urn = value.get("uploadUrl"), value.get("image")
        if not upload_url or not urn:
            raise PublishError("LinkedIn initializeUpload returned no uploadUrl/image")
        put = self.http(
            "PUT",
            upload_url,
            idempotent=True,  # re-uploading the same bytes to the same URL is harmless
            headers={"Authorization": f"Bearer {env('LINKEDIN_ACCESS_TOKEN') or ''}",
                     "Content-Type": "application/octet-stream"},
            data=image,
            timeout=max(float(self.cfg.get("http.timeout", 20)), 60),
        )
        if not put.ok:
            raise self.fail_for(put, "LinkedIn image upload")
        return urn

    @staticmethod
    def body(post: Post, author: str, image_urn: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "author": author,
            "commentary": escape_little_text(post.text),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if image_urn:
            alt = str(post.meta.get("title") or "Hack2Rise poster")[:300]
            body["content"] = {"media": {"id": image_urn, "altText": alt}}
        return body

    def payload_preview(self, post: Post) -> dict[str, Any]:
        author = env("LINKEDIN_PERSON_URN") or "urn:li:person:<looked up at run time>"
        image = "urn:li:image:<uploaded at run time>" if post.image_path else None
        preview: dict[str, Any] = {
            "url": POSTS_URL,
            "LinkedIn-Version": self.version(),
            "body": self.body(post, author, image),
        }
        if post.image_path:
            preview["poster"] = post.image_path
        return preview

    def _publish(self, post: Post) -> str | None:
        author = self.author()
        image_urn: str | None = None
        image = read_image(post.image_path)
        if image is not None:
            try:
                image_urn = self.upload_image(author, image)
            except (PublishError, requests.RequestException) as exc:
                log.warning("linkedin: poster upload failed (%s), posting text only", exc)
        resp = self.versioned_post(POSTS_URL, self.body(post, author, image_urn))
        if image_urn and resp.status_code in (400, 422):
            log.warning("linkedin: post with poster refused (%s), posting text only", short_body(resp))
            resp = self.versioned_post(POSTS_URL, self.body(post, author))
        if resp.status_code in (200, 201):
            return resp.headers.get("x-restli-id") or resp.headers.get("x-linkedin-id") or safe_json(resp).get("id")
        raise self.fail_for(resp, "LinkedIn post")

    def check_credentials(self) -> tuple[bool, str]:
        resp = self.http(
            "GET",
            USERINFO_URL,
            idempotent=True,
            headers={"Authorization": f"Bearer {env('LINKEDIN_ACCESS_TOKEN') or ''}"},
            timeout=15,
        )
        if resp.ok:
            data = safe_json(resp)
            return True, (
                f"{data.get('name', 'member')} (urn:li:person:{data.get('sub')}); posting permission "
                "(w_member_social) is proven by the first post"
            )
        if resp.status_code == 403 and env("LINKEDIN_PERSON_URN"):
            return True, "token accepted, profile lookup not permitted; author comes from LINKEDIN_PERSON_URN"
        if resp.status_code == 401:
            return False, "token invalid or expired (HTTP 401): create a new one (README: LinkedIn)"
        return False, f"userinfo failed: HTTP {resp.status_code} ({short_body(resp)})"
