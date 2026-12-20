import json
from datetime import date
from urllib.parse import parse_qs, quote

import pytest
import requests
import responses
from conftest import FAKE_ENV, api, write_config

from hack2rise_poster.adapters import (
    BlueskyAdapter,
    DiscordAdapter,
    InstagramAdapter,
    LinkedInAdapter,
    MastodonAdapter,
    TelegramAdapter,
    WhatsAppRelayAdapter,
    XAdapter,
)
from hack2rise_poster.adapters.base import request_with_retry, split_message
from hack2rise_poster.adapters.bluesky import build_facets
from hack2rise_poster.adapters.linkedin import auto_version, escape_little_text
from hack2rise_poster.adapters.whatsapp_relay import share_link
from hack2rise_poster.config import load_config
from hack2rise_poster.models import Post

TG = f"https://api.telegram.org/bot{FAKE_ENV['TELEGRAM_BOT_TOKEN']}/sendMessage"
DISCORD = FAKE_ENV["DISCORD_WEBHOOK_URL"] + "?wait=true"


def post_for(platform, text, item, **extra):
    return Post(platform=platform, text=text, source_item_id=item.id, **extra)


def body(call):
    return json.loads(call.request.body)


# ---------------------------------------------------------------- shared retry policy


@responses.activate
def test_retry_never_repeats_2xx(session, sleep, sleeps):
    responses.post("https://x.org/a", json={"ok": True})
    request_with_retry(session, "POST", "https://x.org/a", sleep=sleep)
    assert len(responses.calls) == 1 and sleeps == []


@responses.activate
def test_retry_does_not_repeat_plain_4xx(session, sleep):
    responses.post("https://x.org/a", status=400)
    assert request_with_retry(session, "POST", "https://x.org/a", sleep=sleep).status_code == 400
    assert len(responses.calls) == 1


@responses.activate
def test_post_read_timeout_is_not_retried(session, sleep):
    responses.post("https://x.org/a", body=requests.ReadTimeout("slow"))
    with pytest.raises(requests.ReadTimeout):
        request_with_retry(session, "POST", "https://x.org/a", sleep=sleep)
    assert len(responses.calls) == 1


def test_split_message_respects_limit():
    text = ("Sentence number one is here. " * 30).strip()
    chunks = split_message(text, 200)
    assert len(chunks) > 1 and all(len(c) <= 200 for c in chunks)
    assert " ".join(chunks).replace("\n\n", " ").split() == text.split()


# ---------------------------------------------------------------- Discord


class TestDiscord:
    def adapter(self, cfg, sleep):
        return DiscordAdapter(cfg, sleep=sleep)

    @responses.activate
    def test_ok_exact_payload(self, cfg, fake_env, item, sleep):
        responses.post(DISCORD, json=api("discord_message.json"))
        result = self.adapter(cfg, sleep).publish(post_for("discord", "Hello students", item))
        assert result.status == "ok" and result.post_id == "1316020000000000001"
        assert responses.calls[0].request.url == DISCORD
        assert body(responses.calls[0]) == {
            "content": "Hello students",
            "username": "Hack2Rise",
            "allowed_mentions": {"parse": []},
        }

    @responses.activate
    def test_401(self, cfg, fake_env, item, sleep):
        responses.post(DISCORD, status=401, json={"message": "Invalid Webhook Token"})
        result = self.adapter(cfg, sleep).publish(post_for("discord", "x", item))
        assert result.status == "failed"
        assert "token expired or lacks permission: see README section for Discord" in result.error
        assert len(responses.calls) == 1

    @responses.activate
    def test_429_waits_retry_after_then_succeeds(self, cfg, fake_env, item, sleep, sleeps):
        responses.post(DISCORD, status=429, json={"message": "rate limited", "retry_after": 1.5})
        responses.post(DISCORD, json=api("discord_message.json"))
        result = self.adapter(cfg, sleep).publish(post_for("discord", "x", item))
        assert result.status == "ok" and sleeps == [1.5]

    @responses.activate
    def test_5xx_retries_then_fails(self, cfg, fake_env, item, sleep, sleeps):
        responses.post(DISCORD, status=502)
        result = self.adapter(cfg, sleep).publish(post_for("discord", "x", item))
        assert result.status == "failed" and "HTTP 502" in result.error
        assert len(responses.calls) == 3 and sleeps == [1.0, 2.0]

    @responses.activate
    def test_long_text_is_split(self, cfg, fake_env, item, sleep):
        responses.post(DISCORD, json=api("discord_message.json"))
        text = ("A sentence for students. " * 120).strip()
        assert self.adapter(cfg, sleep).publish(post_for("discord", text, item)).status == "ok"
        assert len(responses.calls) == 2 and all(len(body(c)["content"]) <= 2000 for c in responses.calls)

    def test_skip_reasons(self, cfg, clean_env):
        adapter = DiscordAdapter(cfg)
        assert not adapter.enabled() and "DISCORD_WEBHOOK_URL" in adapter.skip_reason()


# ---------------------------------------------------------------- Telegram


class TestTelegram:
    @responses.activate
    def test_ok_exact_payload(self, cfg, fake_env, item, sleep):
        responses.post(TG, json=api("telegram_message.json"))
        result = TelegramAdapter(cfg, sleep=sleep).publish(post_for("telegram", "<b>Hi</b>", item))
        assert result.status == "ok" and result.post_id == "42"
        assert body(responses.calls[0]) == {
            "chat_id": "@hack2rise_test",
            "text": "<b>Hi</b>",
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "link_preview_options": {"is_disabled": False},
        }

    @responses.activate
    def test_429_retry_after_then_ok(self, cfg, fake_env, item, sleep, sleeps):
        responses.post(TG, status=429, json=api("telegram_429.json"))
        responses.post(TG, json=api("telegram_message.json"))
        assert TelegramAdapter(cfg, sleep=sleep).publish(post_for("telegram", "x", item)).status == "ok"
        assert sleeps == [3.0]

    @responses.activate
    def test_bad_html_resent_as_plain_text(self, cfg, fake_env, item, sleep):
        responses.post(TG, status=400, json={"ok": False, "description": "Bad Request: can't parse entities"})
        responses.post(TG, json=api("telegram_message.json"))
        result = TelegramAdapter(cfg, sleep=sleep).publish(post_for("telegram", "<b>Hi &amp; bye", item))
        assert result.status == "ok"
        second = body(responses.calls[1])
        assert "parse_mode" not in second and second["text"] == "Hi & bye"

    @responses.activate
    def test_401(self, cfg, fake_env, item, sleep):
        responses.post(TG, status=401, json={"ok": False, "description": "Unauthorized"})
        result = TelegramAdapter(cfg, sleep=sleep).publish(post_for("telegram", "x", item))
        assert result.status == "failed" and "README section for Telegram" in result.error

    @responses.activate
    def test_5xx_retries_then_fails(self, cfg, fake_env, item, sleep):
        responses.post(TG, status=500)
        assert TelegramAdapter(cfg, sleep=sleep).publish(post_for("telegram", "x", item)).status == "failed"
        assert len(responses.calls) == 3


# ---------------------------------------------------------------- WhatsApp relay


def test_share_link_is_fully_url_encoded():
    text = "Hi & bye\n#1 https://x.org/a?b=c"
    assert share_link(text) == "https://wa.me/?text=Hi%20%26%20bye%0A%231%20https%3A%2F%2Fx.org%2Fa%3Fb%3Dc"


@responses.activate
def test_whatsapp_relay_goes_to_owner_with_button(cfg, fake_env, item, sleep):
    responses.post(TG, json=api("telegram_message.json"))
    text = f"*Pick* & more\n{item.url}"
    relay = WhatsAppRelayAdapter(cfg, sleep=sleep)
    relay.slot = 2
    assert relay.publish(post_for("whatsapp", text, item)).status == "ok"
    sent = body(responses.calls[0])
    assert sent["chat_id"] == "987654321" and sent["parse_mode"] == "HTML"
    assert "WhatsApp ready" in sent["text"] and "slot 2 (13:00 IST)" in sent["text"]
    assert "<pre>*Pick* &amp; more" in sent["text"]
    assert sent["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://wa.me/?text=" + quote(text, safe="")


# ---------------------------------------------------------------- LinkedIn


class TestLinkedIn:
    POSTS = "https://api.linkedin.com/rest/posts"

    @pytest.fixture
    def li_cfg(self, root):
        write_config(root, {"platforms": {"linkedin": {"enabled": True, "version": "202504"}}})
        return load_config(root)

    @responses.activate
    def test_ok_exact_request(self, li_cfg, fake_env, item, sleep):
        responses.post(self.POSTS, status=201, headers={"x-restli-id": "urn:li:share:7300"})
        result = LinkedInAdapter(li_cfg, sleep=sleep).publish(post_for("linkedin", "New pick (SIH) #Hack2Rise", item))
        assert result.status == "ok" and result.post_id == "urn:li:share:7300"
        request = responses.calls[0].request
        assert request.headers["Authorization"] == "Bearer linkedinSECRETtoken123"
        assert request.headers["LinkedIn-Version"] == "202504"
        assert request.headers["X-Restli-Protocol-Version"] == "2.0.0"
        assert request.headers["Content-Type"] == "application/json"
        assert json.loads(request.body) == {
            "author": "urn:li:person:AbC123xYz",
            "commentary": "New pick \\(SIH\\) {hashtag|\\#|Hack2Rise}",
            "visibility": "PUBLIC",
            "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                             "thirdPartyDistributionChannels": []},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }

    @responses.activate
    def test_author_looked_up_when_urn_missing(self, li_cfg, fake_env, clean_env, item, sleep):
        clean_env.delenv("LINKEDIN_PERSON_URN")
        responses.get("https://api.linkedin.com/v2/userinfo", json=api("linkedin_userinfo.json"))
        responses.post(self.POSTS, status=201, headers={"x-restli-id": "urn:li:share:1"})
        assert LinkedInAdapter(li_cfg, sleep=sleep).publish(post_for("linkedin", "x", item)).status == "ok"
        assert json.loads(responses.calls[1].request.body)["author"] == "urn:li:person:AbC123xYz"

    @responses.activate
    def test_version_error_tells_owner_to_bump(self, li_cfg, fake_env, item, sleep):
        responses.post(self.POSTS, status=426, json={"message": "Requested version 20250401 is not active"})
        result = LinkedInAdapter(li_cfg, sleep=sleep).publish(post_for("linkedin", "x", item))
        assert result.status == "failed" and "current YYYYMM" in result.error and "202504" in result.error

    @responses.activate
    def test_401(self, li_cfg, fake_env, item, sleep):
        responses.post(self.POSTS, status=401, json={"message": "Expired token"})
        result = LinkedInAdapter(li_cfg, sleep=sleep).publish(post_for("linkedin", "x", item))
        assert "README section for LinkedIn" in result.error

    @responses.activate
    def test_429_then_ok(self, li_cfg, fake_env, item, sleep, sleeps):
        responses.post(self.POSTS, status=429, headers={"Retry-After": "4"})
        responses.post(self.POSTS, status=201, headers={"x-restli-id": "urn:li:share:2"})
        assert LinkedInAdapter(li_cfg, sleep=sleep).publish(post_for("linkedin", "x", item)).status == "ok"
        assert sleeps == [4.0]

    @responses.activate
    def test_5xx_retries_then_fails(self, li_cfg, fake_env, item, sleep):
        responses.post(self.POSTS, status=503)
        assert LinkedInAdapter(li_cfg, sleep=sleep).publish(post_for("linkedin", "x", item)).status == "failed"
        assert len(responses.calls) == 3

    def test_escape_keeps_urls(self):
        text = "Win (₹1L) @ BIEC #Hackathon #1 https://x.org/a_b(c)."
        assert escape_little_text(text) == (
            "Win \\(₹1L\\) \\@ BIEC {hashtag|\\#|Hackathon} \\#1 https://x.org/a_b(c\\)."
        )

    def test_auto_version(self):
        assert auto_version(date(2026, 12, 12)) == "202610"
        assert auto_version(date(2026, 1, 5)) == "202511"


# ---------------------------------------------------------------- Instagram


class TestInstagram:
    BASE = "https://graph.facebook.com/v25.0"

    def ig_post(self, item):
        return post_for("instagram", "Caption #Hack2Rise", item, image_url="https://raw.example.org/c.jpg")

    @responses.activate
    def test_three_steps_with_polling(self, cfg, fake_env, item, sleep, sleeps):
        user = FAKE_ENV["IG_USER_ID"]
        responses.post(f"{self.BASE}/{user}/media", json=api("instagram_container.json"))
        status_url = f"{self.BASE}/17890000000000001"
        responses.get(status_url, json={"status_code": "IN_PROGRESS"})
        responses.get(status_url, json={"status_code": "FINISHED"})
        responses.post(f"{self.BASE}/{user}/media_publish", json=api("instagram_publish.json"))
        result = InstagramAdapter(cfg, sleep=sleep).publish(self.ig_post(item))
        assert result.status == "ok" and result.post_id == "17890000000000999"
        create = parse_qs(responses.calls[0].request.body)
        assert create == {"image_url": ["https://raw.example.org/c.jpg"], "caption": ["Caption #Hack2Rise"],
                          "access_token": ["igSECRETtoken123456"]}
        assert "fields=status_code" in responses.calls[1].request.url
        assert parse_qs(responses.calls[3].request.body)["creation_id"] == ["17890000000000001"]
        assert sleeps == [2.0]

    @responses.activate
    def test_page_publishing_authorization_hint(self, cfg, fake_env, item, sleep):
        responses.post(
            f"{self.BASE}/{FAKE_ENV['IG_USER_ID']}/media", status=400,
            json={"error": {"message": "The Page requires Page Publishing Authorization to be completed"}},
        )
        result = InstagramAdapter(cfg, sleep=sleep).publish(self.ig_post(item))
        assert result.status == "failed" and "Page Publishing Authorization (PPA)" in result.error

    @responses.activate
    def test_container_error(self, cfg, fake_env, item, sleep):
        responses.post(f"{self.BASE}/{FAKE_ENV['IG_USER_ID']}/media", json={"id": "c1"})
        responses.get(f"{self.BASE}/c1", json={"status_code": "ERROR"})
        result = InstagramAdapter(cfg, sleep=sleep).publish(self.ig_post(item))
        assert result.status == "failed" and "public JPEG" in result.error

    @responses.activate
    def test_401_and_429(self, cfg, fake_env, item, sleep, sleeps):
        url = f"{self.BASE}/{FAKE_ENV['IG_USER_ID']}/media"
        responses.post(url, status=429, headers={"Retry-After": "2"})
        responses.post(url, status=401, json={"error": {"message": "expired"}})
        result = InstagramAdapter(cfg, sleep=sleep).publish(self.ig_post(item))
        assert sleeps == [2.0] and "README section for Instagram" in result.error

    def test_needs_public_image(self, cfg, fake_env, item):
        result = InstagramAdapter(cfg).publish(post_for("instagram", "x", item))
        assert result.status == "failed" and "public image URL" in result.error


# ---------------------------------------------------------------- Bluesky


class TestBluesky:
    SVC = "https://bsky.social/xrpc"

    def test_facet_byte_offsets(self):
        text = "🔥 ₹1L prize https://x.org/a #Hack2Rise"
        facets = build_facets(text)
        assert facets[0]["index"] == {"byteStart": 17, "byteEnd": 32}
        assert facets[0]["features"][0] == {"$type": "app.bsky.richtext.facet#link", "uri": "https://x.org/a"}
        assert facets[1]["index"] == {"byteStart": 33, "byteEnd": 43}
        assert facets[1]["features"][0]["tag"] == "Hack2Rise"
        raw = text.encode("utf-8")
        assert raw[17:32].decode() == "https://x.org/a" and raw[33:43].decode() == "#Hack2Rise"

    @responses.activate
    def test_session_then_record(self, cfg, fake_env, item, sleep):
        responses.post(f"{self.SVC}/com.atproto.server.createSession", json=api("bluesky_session.json"))
        responses.post(f"{self.SVC}/com.atproto.repo.createRecord", json=api("bluesky_record.json"))
        adapter = BlueskyAdapter(cfg, sleep=sleep)
        adapter.clock = lambda: "2026-12-12T03:30:00.000Z"
        text = f"🔥 SIH is open\n{item.url}"
        post = post_for("bluesky", text, item, meta={"url": item.url, "title": "SIH", "summary": "Teams of 6"})
        result = adapter.publish(post)
        assert result.status == "ok" and result.post_id.startswith("at://did:plc:hack2rise123")
        assert body(responses.calls[0]) == {"identifier": "hack2rise.bsky.social", "password": "abcd-efgh-ijkl-mnop"}
        create = responses.calls[1].request
        assert create.headers["Authorization"] == "Bearer jwt-access-token"
        sent = json.loads(create.body)
        assert sent["repo"] == "did:plc:hack2rise123" and sent["collection"] == "app.bsky.feed.post"
        record = sent["record"]
        assert record["$type"] == "app.bsky.feed.post" and record["text"] == text
        assert record["createdAt"] == "2026-12-12T03:30:00.000Z"
        start = len("🔥 SIH is open\n".encode())
        assert record["facets"][0]["index"] == {"byteStart": start, "byteEnd": start + len(item.url.encode())}
        assert record["embed"]["external"]["uri"] == item.url

    @responses.activate
    def test_bad_password(self, cfg, fake_env, item, sleep):
        responses.post(f"{self.SVC}/com.atproto.server.createSession", status=401, json={"error": "AuthFactor"})
        result = BlueskyAdapter(cfg, sleep=sleep).publish(post_for("bluesky", "x", item))
        assert result.status == "failed" and "README section for Bluesky" in result.error
        assert "abcd-efgh-ijkl-mnop" not in result.error

    @responses.activate
    def test_429_then_ok_and_5xx(self, cfg, fake_env, item, sleep, sleeps):
        session_url = f"{self.SVC}/com.atproto.server.createSession"
        responses.post(session_url, status=429, headers={"Retry-After": "1"})
        responses.post(session_url, json=api("bluesky_session.json"))
        responses.post(f"{self.SVC}/com.atproto.repo.createRecord", status=500)
        responses.get(f"{self.SVC}/com.atproto.repo.getRecord", status=400, json={"error": "RecordNotFound"})
        result = BlueskyAdapter(cfg, sleep=sleep).publish(post_for("bluesky", "x", item))
        assert result.status == "failed" and sleeps[0] == 1.0
        assert len(responses.calls) == 2 + 3 + 1  # login x2, createRecord x3, then "did it go out?" check


# ---------------------------------------------------------------- Mastodon


class TestMastodon:
    URL = "https://mastodon.social/api/v1/statuses"

    @responses.activate
    def test_ok_with_idempotency_key(self, cfg, fake_env, item, sleep):
        responses.post(self.URL, json=api("mastodon_status.json"))
        result = MastodonAdapter(cfg, sleep=sleep).publish(post_for("mastodon", "Hi #Hack2Rise", item))
        assert result.status == "ok" and result.post_id == "113650000000000001"
        request = responses.calls[0].request
        assert request.headers["Authorization"] == "Bearer mastodonSECRETtoken123"
        assert request.headers["Idempotency-Key"] == item.id
        assert parse_qs(request.body) == {"status": ["Hi #Hack2Rise"]}

    @responses.activate
    def test_429_then_ok(self, cfg, fake_env, item, sleep, sleeps):
        responses.post(self.URL, status=429, headers={"Retry-After": "2"})
        responses.post(self.URL, json=api("mastodon_status.json"))
        assert MastodonAdapter(cfg, sleep=sleep).publish(post_for("mastodon", "x", item)).status == "ok"
        assert sleeps == [2.0]

    @responses.activate
    def test_401_and_5xx(self, cfg, fake_env, item, sleep):
        responses.post(self.URL, status=500)
        responses.post(self.URL, status=500)
        responses.post(self.URL, status=403, json={"error": "forbidden"})
        result = MastodonAdapter(cfg, sleep=sleep).publish(post_for("mastodon", "x", item))
        assert result.status == "failed" and "README section for Mastodon" in result.error

    @responses.activate
    def test_instance_char_limit(self, root, fake_env):
        write_config(root, {"platforms": {"mastodon": {"enabled": True}}})
        responses.get("https://mastodon.social/api/v2/instance",
                      json={"configuration": {"statuses": {"max_characters": 1000}}})
        assert MastodonAdapter(load_config(root)).char_limit() == 1000


def test_x_stub_always_skipped(cfg, fake_env):
    adapter = XAdapter(cfg)
    assert adapter.enabled() is False and "not built" in adapter.skip_reason()


def test_dry_run_makes_no_http(cfg, fake_env, item):
    with responses.RequestsMock() as rsps:
        result = DiscordAdapter(cfg, dry_run=True).publish(post_for("discord", "x", item))
        assert result.status == "dry_run" and len(rsps.calls) == 0
