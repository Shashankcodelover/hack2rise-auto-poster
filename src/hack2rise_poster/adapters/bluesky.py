"""Bluesky via atproto XRPC with an app password.

Links and hashtags need facets (UTF-8 byte offsets). The poster goes up with uploadBlob and is shown as
an image embed; without one the post gets a link card. Each post carries a fixed record key, so a retry
after a network error can never create a second copy.
"""

from __future__ import annotations

import io
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import requests
from PIL import Image, UnidentifiedImageError

from ..config import env
from ..models import Post
from ..validate import HASHTAG_RE, TRAILING, URL_RE
from .base import Adapter, PublishError, log, read_image, safe_json, short_body

TID_ALPHABET = "234567abcdefghijklmnopqrstuvwxyz"
MAX_BLOB_BYTES = 1_000_000


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def make_tid(micros: int | None = None, clock_id: int = 0) -> str:
    """atproto TID record key: 13 base32-sortable chars of (microseconds << 10 | clock id)."""
    micros = time.time_ns() // 1000 if micros is None else micros
    value = ((micros & ((1 << 53) - 1)) << 10) | (clock_id & 0x3FF)
    return "".join(TID_ALPHABET[(value >> (5 * (12 - i))) & 31] for i in range(13))


def build_facets(text: str) -> list[dict[str, Any]]:
    facets: list[dict[str, Any]] = []

    def byte_range(start: int, end: int) -> dict[str, int]:
        byte_start = len(text[:start].encode("utf-8"))
        return {"byteStart": byte_start, "byteEnd": byte_start + len(text[start:end].encode("utf-8"))}

    for match in URL_RE.finditer(text):
        url = match.group(0).rstrip(TRAILING)
        start = match.start()
        facets.append({
            "index": byte_range(start, start + len(url)),
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
        })
    without_urls = URL_RE.sub(lambda m: " " * len(m.group(0)), text)
    for match in HASHTAG_RE.finditer(without_urls):
        facets.append({
            "index": byte_range(match.start(), match.end()),
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": match.group(1)}],
        })
    facets.sort(key=lambda f: f["index"]["byteStart"])
    return facets


def image_size(data: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(data)) as img:
            return img.size
    except (UnidentifiedImageError, OSError, ValueError):
        return None


class BlueskyAdapter(Adapter):
    name = "bluesky"
    title = "Bluesky"
    required_secrets = ("BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD")
    clock: Callable[[], str] = staticmethod(_utc_iso)

    def service(self) -> str:
        return str(self.settings.get("service", "https://bsky.social")).rstrip("/")

    def char_limit(self) -> int:
        return min(300, int(self.settings.get("max_chars", 300)))

    def link_embed(self, post: Post) -> dict[str, Any] | None:
        url = post.meta.get("url")
        if not url:
            return None
        return {
            "$type": "app.bsky.embed.external",
            "external": {
                "uri": url,
                "title": str(post.meta.get("title", ""))[:300],
                "description": str(post.meta.get("summary", ""))[:300],
            },
        }

    def image_embed(self, post: Post, blob: dict[str, Any], size: tuple[int, int] | None) -> dict[str, Any]:
        image: dict[str, Any] = {"alt": str(post.meta.get("title") or "Hack2Rise poster")[:1000], "image": blob}
        if size and size[0] > 0 and size[1] > 0:
            image["aspectRatio"] = {"width": size[0], "height": size[1]}
        return {"$type": "app.bsky.embed.images", "images": [image]}

    def record(self, post: Post, embed: dict[str, Any] | None = None, *, use_link: bool = True) -> dict[str, Any]:
        record: dict[str, Any] = {
            "$type": "app.bsky.feed.post",
            "text": post.text,
            "createdAt": self.clock(),
            "langs": ["en"],
        }
        facets = build_facets(post.text)
        if facets:
            record["facets"] = facets
        embed = embed or (self.link_embed(post) if use_link else None)
        if embed:
            record["embed"] = embed
        return record

    def payload_preview(self, post: Post) -> dict[str, Any]:
        preview: dict[str, Any] = {"collection": "app.bsky.feed.post", "record": self.record(post)}
        if post.image_path:
            preview["poster"] = post.image_path
            preview["record"]["embed"] = {"$type": "app.bsky.embed.images", "images": "<poster uploaded at run time>"}
        return preview

    def _session(self) -> dict[str, Any]:
        resp = self.http(
            "POST",
            f"{self.service()}/xrpc/com.atproto.server.createSession",
            idempotent=True,  # logging in twice is harmless
            json={"identifier": (env("BLUESKY_HANDLE") or "").lstrip("@"), "password": env("BLUESKY_APP_PASSWORD")},
        )
        if not resp.ok:
            if resp.status_code in (400, 401):
                raise PublishError(
                    "token expired or lacks permission: see README section for Bluesky (check BLUESKY_HANDLE and "
                    f"use an App Password, not your login password) ({short_body(resp)})",
                    resp.status_code,
                )
            raise self.fail_for(resp, "Bluesky login")
        data = safe_json(resp)
        if not data.get("accessJwt") or not data.get("did"):
            raise PublishError("Bluesky login returned no session")
        return data

    def upload_blob(self, session: dict[str, Any], data: bytes) -> dict[str, Any]:
        if len(data) > MAX_BLOB_BYTES:
            raise PublishError(f"poster is {len(data)} bytes, over Bluesky's {MAX_BLOB_BYTES}")
        resp = self.http(
            "POST",
            f"{self.service()}/xrpc/com.atproto.repo.uploadBlob",
            idempotent=True,  # an unreferenced blob is discarded by the server
            headers={"Authorization": f"Bearer {session['accessJwt']}", "Content-Type": "image/jpeg"},
            data=data,
            timeout=max(float(self.cfg.get("http.timeout", 20)), 60),
        )
        if not resp.ok:
            raise self.fail_for(resp, "Bluesky uploadBlob")
        blob = safe_json(resp).get("blob")
        if not isinstance(blob, dict):
            raise PublishError("Bluesky uploadBlob returned no blob")
        return blob

    def _exists(self, session: dict[str, Any], rkey: str) -> bool:
        try:
            resp = self.http(
                "GET",
                f"{self.service()}/xrpc/com.atproto.repo.getRecord",
                idempotent=True,
                params={"repo": session["did"], "collection": "app.bsky.feed.post", "rkey": rkey},
            )
            return resp.ok
        except requests.RequestException:
            return False

    def _create(self, session: dict[str, Any], record: dict[str, Any], rkey: str) -> requests.Response | None:
        """createRecord with a fixed rkey. Returns None when a network error hid the outcome and the
        record does not exist."""
        try:
            return self.http(
                "POST",
                f"{self.service()}/xrpc/com.atproto.repo.createRecord",
                headers={"Authorization": f"Bearer {session['accessJwt']}"},
                json={"repo": session["did"], "collection": "app.bsky.feed.post", "rkey": rkey, "record": record},
            )
        except requests.RequestException as exc:
            log.warning("bluesky: createRecord network error (%s), checking whether it went out", exc)
            return None

    def _uri(self, session: dict[str, Any], rkey: str) -> str:
        return f"at://{session['did']}/app.bsky.feed.post/{rkey}"

    def _publish(self, post: Post) -> str | None:
        session = self._session()
        embed: dict[str, Any] | None = None
        data = read_image(post.image_path)
        if data is not None:
            try:
                embed = self.image_embed(post, self.upload_blob(session, data), image_size(data))
            except (PublishError, requests.RequestException) as exc:
                log.warning("bluesky: poster upload failed (%s), using a link card", exc)

        rkey = make_tid()
        resp = self._create(session, self.record(post, embed), rkey)
        if resp is not None and embed and resp.status_code == 400:
            log.warning("bluesky: post with poster refused (%s), using a link card", short_body(resp))
            rkey = make_tid(clock_id=1)
            resp = self._create(session, self.record(post), rkey)
        if resp is not None and resp.ok:
            return safe_json(resp).get("uri") or self._uri(session, rkey)
        if self._exists(session, rkey):  # it went out despite the error
            return self._uri(session, rkey)
        if resp is None:
            raise PublishError("Bluesky createRecord failed with a network error and the post is not live")
        raise self.fail_for(resp, "Bluesky post")

    def check_credentials(self) -> tuple[bool, str]:
        session = self._session()
        return True, f"@{session.get('handle', env('BLUESKY_HANDLE'))}"
