"""Posters: download and resize once, attach on every platform, and fall back to text whenever an image fails.

Every request a live run makes is answered by `responses` with the real API's shape, so these tests show
what happens the first time real credentials are used.
"""

import io
import json
import logging
import re
from pathlib import Path

import pytest
import responses
from conftest import FAKE_ENV, NOW, api, write_config
from PIL import Image

from hack2rise_poster.adapters import (
    BlueskyAdapter,
    DiscordAdapter,
    LinkedInAdapter,
    MastodonAdapter,
    TelegramAdapter,
)
from hack2rise_poster.adapters.base import PublishError
from hack2rise_poster.card import (
    SMALL_MAX_BYTES,
    PosterError,
    download_image,
    instagram_fit,
    prepare_poster,
)
from hack2rise_poster.config import load_config
from hack2rise_poster.models import Post
from hack2rise_poster.runner import run

POSTER = "https://images.example.org/poster.png"
TG_BASE = f"https://api.telegram.org/bot{FAKE_ENV['TELEGRAM_BOT_TOKEN']}"
DISCORD = FAKE_ENV["DISCORD_WEBHOOK_URL"] + "?wait=true"


def png(size=(800, 1000), mode="RGBA", noisy=False) -> bytes:
    if noisy:  # random pixels do not compress: forces the size-reduction path
        import os

        image = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    else:
        image = Image.new(mode, size, (200, 80, 40, 128) if mode == "RGBA" else (200, 80, 40))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def jpeg_file(tmp_path: Path, size=(1200, 900)) -> Path:
    path = tmp_path / "poster.jpg"
    Image.new("RGB", size, (20, 20, 20)).save(path, "JPEG")
    return path


def multipart_has_file(call, field: str) -> bool:
    return f'name="{field}"'.encode() in call.request.body


# ---------------------------------------------------------------- download and resize


@responses.activate
def test_png_with_transparency_becomes_two_jpegs(cfg, item, session, tmp_path):
    responses.get(POSTER, body=png(), content_type="image/png")
    item.image_url = POSTER
    poster = prepare_poster(item, cfg, session, tmp_path)
    for path in (poster.standard, poster.small):
        with Image.open(path) as image:
            assert image.format == "JPEG" and image.mode == "RGB"
    assert poster.small.stat().st_size <= SMALL_MAX_BYTES


@responses.activate
def test_big_noisy_poster_is_shrunk_under_the_bluesky_limit(cfg, item, session, tmp_path):
    responses.get(POSTER, body=png((1800, 1800), "RGB", noisy=True), content_type="image/png")
    item.image_url = POSTER
    poster = prepare_poster(item, cfg, session, tmp_path)
    assert poster.small.stat().st_size <= SMALL_MAX_BYTES
    assert max(poster.width, poster.height) <= 2048 and poster.standard.stat().st_size <= 5 * 1024 * 1024


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"status": 404}, "HTTP 404"),
        ({"body": b"<html>login</html>", "content_type": "text/html"}, "not an image"),
        ({"body": b"not really an image", "content_type": "image/jpeg"}, "not a readable image"),
        ({"body": b"", "content_type": "image/jpeg"}, "empty"),
        ({"body": png((30, 30), "RGB"), "content_type": "image/png"}, "too small"),
    ],
)
@responses.activate
def test_bad_posters_raise_clear_poster_errors(session, kwargs, message):
    responses.get(POSTER, **kwargs)
    with pytest.raises(PosterError, match=message):
        download_image(POSTER, session, 5 * 1024 * 1024, 10)


@responses.activate
def test_oversized_download_is_refused(session):
    responses.get(POSTER, body=b"x" * 2048, content_type="image/jpeg")
    with pytest.raises(PosterError, match="larger than"):
        download_image(POSTER, session, 1024, 10)


@pytest.mark.parametrize(("size", "expected"), [((1000, 3000), (1080, 1350)), ((3000, 1000), (1080, 566)),
                                                 ((1000, 1000), (1080, 1080)), ((1600, 900), (1080, 608))])
def test_instagram_fit_keeps_ratio_inside_4_5_to_1_91(size, expected):
    out = instagram_fit(Image.new("RGB", size, "white"))
    assert out.size == expected
    assert 0.8 <= out.width / out.height <= 1.91


# ---------------------------------------------------------------- each platform with a poster


@responses.activate
def test_discord_uploads_poster_then_falls_back_to_text(cfg, fake_env, item, sleep, tmp_path):
    path = str(jpeg_file(tmp_path))
    responses.post(DISCORD, json=api("discord_message.json"))
    result = DiscordAdapter(cfg, sleep=sleep).publish(Post("discord", f"Hi {item.url}", path, item.id))
    assert result.status == "ok" and multipart_has_file(responses.calls[0], "files[0]")

    responses.reset()
    responses.post(DISCORD, status=400, json={"message": "Invalid image", "code": 50035})
    responses.post(DISCORD, json=api("discord_message.json"))
    result = DiscordAdapter(cfg, sleep=sleep).publish(Post("discord", f"Hi {item.url}", path, item.id))
    assert result.status == "ok" and len(responses.calls) == 2
    assert json.loads(responses.calls[1].request.body)["content"].startswith("Hi")


@responses.activate
def test_telegram_photo_caption_then_text_fallback(cfg, fake_env, item, sleep, tmp_path):
    path = str(jpeg_file(tmp_path))
    responses.post(f"{TG_BASE}/sendPhoto", json={"ok": True, "result": {"message_id": 7}})
    result = TelegramAdapter(cfg, sleep=sleep).publish(Post("telegram", "<b>Hi</b>", path, item.id))
    assert result.post_id == "7" and multipart_has_file(responses.calls[0], "photo")
    assert b'name="parse_mode"' in responses.calls[0].request.body

    responses.reset()
    responses.post(f"{TG_BASE}/sendPhoto", status=400,
                   json={"ok": False, "description": "Bad Request: IMAGE_PROCESS_FAILED"})
    responses.post(f"{TG_BASE}/sendMessage", json=api("telegram_message.json"))
    result = TelegramAdapter(cfg, sleep=sleep).publish(Post("telegram", "<b>Hi</b>", path, item.id))
    assert result.status == "ok" and responses.calls[1].request.url.endswith("/sendMessage")


@responses.activate
def test_telegram_permission_error_is_not_hidden_by_text_fallback(cfg, fake_env, item, sleep, tmp_path):
    responses.post(f"{TG_BASE}/sendPhoto", status=403, json={"ok": False, "description": "Forbidden"})
    result = TelegramAdapter(cfg, sleep=sleep).publish(Post("telegram", "Hi", str(jpeg_file(tmp_path)), item.id))
    assert result.status == "failed" and "admin" in result.error and len(responses.calls) == 1


def _tg_check(member: dict, chat_type="channel"):
    responses.post(f"{TG_BASE}/getMe", json={"ok": True, "result": {"id": 42, "username": "hack2rise_bot"}})
    responses.post(f"{TG_BASE}/getChat", json={"ok": True, "result": {"type": chat_type, "title": "Hack2Rise"}})
    responses.post(f"{TG_BASE}/getChatMember", json={"ok": True, "result": member})


@responses.activate
def test_telegram_check_credentials_needs_admin_with_post_rights(cfg, fake_env, sleep):
    _tg_check({"status": "administrator", "can_post_messages": True})
    assert TelegramAdapter(cfg, sleep=sleep).check_credentials() == (True, "bot @hack2rise_bot can post in 'Hack2Rise'")
    responses.reset()
    _tg_check({"status": "member"})
    ok, message = TelegramAdapter(cfg, sleep=sleep).check_credentials()
    assert not ok and "not an admin" in message


LI_IMAGE = "https://api.linkedin.com/rest/images?action=initializeUpload"
LI_POSTS = "https://api.linkedin.com/rest/posts"
LI_UPLOAD = "https://www.linkedin.com/dms-uploads/abc"


@pytest.fixture
def li_cfg(root):
    write_config(root, {"platforms": {"linkedin": {"enabled": True}}})
    return load_config(root)


@responses.activate
def test_linkedin_uploads_image_and_attaches_it(li_cfg, fake_env, item, sleep, tmp_path):
    responses.post(LI_IMAGE, json={"value": {"uploadUrl": LI_UPLOAD, "image": "urn:li:image:C4E"}})
    responses.put(LI_UPLOAD, status=201)
    responses.post(LI_POSTS, status=201, headers={"x-restli-id": "urn:li:share:1"})
    post = Post("linkedin", f"Hi {item.url} #Hack2Rise", str(jpeg_file(tmp_path)), item.id, meta={"title": "SIH"})
    result = LinkedInAdapter(li_cfg, sleep=sleep).publish(post)
    assert result.post_id == "urn:li:share:1"
    init, put, created = responses.calls
    assert json.loads(init.request.body) == {"initializeUploadRequest": {"owner": FAKE_ENV["LINKEDIN_PERSON_URN"]}}
    assert put.request.headers["Content-Type"] == "application/octet-stream"
    body = json.loads(created.request.body)
    assert body["content"] == {"media": {"id": "urn:li:image:C4E", "altText": "SIH"}}
    assert "{hashtag|\\#|Hack2Rise}" in body["commentary"]


@responses.activate
def test_linkedin_image_failure_posts_text_only(li_cfg, fake_env, item, sleep, tmp_path):
    responses.post(LI_IMAGE, status=403, json={"message": "Not enough permissions"})
    responses.post(LI_POSTS, status=201, headers={"x-restli-id": "urn:li:share:2"})
    result = LinkedInAdapter(li_cfg, sleep=sleep).publish(Post("linkedin", "Hi", str(jpeg_file(tmp_path)), item.id))
    assert result.post_id == "urn:li:share:2"
    assert "content" not in json.loads(responses.calls[-1].request.body)


@responses.activate
def test_linkedin_moves_to_older_version_when_refused(li_cfg, fake_env, item, sleep):
    responses.post(LI_POSTS, status=426, json={"message": "Requested version 20261000 is not active"})
    responses.post(LI_POSTS, status=201, headers={"x-restli-id": "urn:li:share:3"})
    adapter = LinkedInAdapter(li_cfg, sleep=sleep)
    assert adapter.publish(Post("linkedin", "Hi", None, item.id)).post_id == "urn:li:share:3"
    first, second = (c.request.headers["LinkedIn-Version"] for c in responses.calls)
    assert int(second) < int(first)


MASTO = "https://mastodon.social"


@pytest.fixture
def masto_cfg(root):
    write_config(root, {"platforms": {"mastodon": {"enabled": True}}})
    return load_config(root)


@responses.activate
def test_mastodon_waits_for_media_processing_then_posts(masto_cfg, fake_env, item, sleep, sleeps, tmp_path):
    responses.get(f"{MASTO}/api/v2/instance", json={"configuration": {"statuses": {"max_characters": 500}}})
    responses.post(f"{MASTO}/api/v2/media", status=202, json={"id": "m1", "url": None})
    responses.get(f"{MASTO}/api/v1/media/m1", status=206, json={"id": "m1", "url": None})
    responses.get(f"{MASTO}/api/v1/media/m1", json={"id": "m1", "url": "https://files/m1.jpg"})
    responses.post(f"{MASTO}/api/v1/statuses", json=api("mastodon_status.json"))
    result = MastodonAdapter(masto_cfg, sleep=sleep).publish(Post("mastodon", "Hi", str(jpeg_file(tmp_path)), item.id))
    assert result.status == "ok" and len(sleeps) == 2
    status = responses.calls[-1].request
    assert "media_ids%5B%5D=m1" in status.body and status.headers["Idempotency-Key"] == item.id


@responses.activate
def test_mastodon_refused_media_reposts_text_with_new_key(masto_cfg, fake_env, item, sleep, tmp_path):
    responses.post(f"{MASTO}/api/v2/media", json={"id": "m1", "url": "https://files/m1.jpg"})
    responses.post(f"{MASTO}/api/v1/statuses", status=422, json={"error": "Validation failed: media"})
    responses.post(f"{MASTO}/api/v1/statuses", json=api("mastodon_status.json"))
    adapter = MastodonAdapter(masto_cfg, sleep=sleep)
    adapter._limit = 500
    assert adapter.publish(Post("mastodon", "Hi", str(jpeg_file(tmp_path)), item.id)).status == "ok"
    keys = [c.request.headers.get("Idempotency-Key") for c in responses.calls if c.request.url.endswith("statuses")]
    assert keys == [item.id, f"{item.id}-noimg"]


@pytest.mark.parametrize(
    ("scopes", "ok"),
    [(["read", "write:statuses", "write:media"], True), (["read", "write"], True), (["read", "write:statuses"], False)],
)
@responses.activate
def test_mastodon_check_credentials_reads_scopes(masto_cfg, fake_env, sleep, scopes, ok):
    responses.get(f"{MASTO}/api/v1/apps/verify_credentials", json={"name": "Hack2Rise", "scopes": scopes})
    passed, message = MastodonAdapter(masto_cfg, sleep=sleep).check_credentials()
    assert passed is ok and (ok or "write:media" in message)


SKY = "https://bsky.social/xrpc"


@pytest.fixture
def sky_cfg(root):
    write_config(root, {"platforms": {"bluesky": {"enabled": True}}})
    return load_config(root)


@responses.activate
def test_bluesky_embeds_poster_with_aspect_ratio(sky_cfg, fake_env, item, sleep, tmp_path):
    responses.post(f"{SKY}/com.atproto.server.createSession", json=api("bluesky_session.json"))
    blob = {"$type": "blob", "ref": {"$link": "bafk"}, "mimeType": "image/jpeg", "size": 1234}
    responses.post(f"{SKY}/com.atproto.repo.uploadBlob", json={"blob": blob})
    responses.post(f"{SKY}/com.atproto.repo.createRecord", json=api("bluesky_record.json"))
    post = Post("bluesky", f"Hi {item.url}", str(jpeg_file(tmp_path, (1200, 900))), item.id,
                meta={"url": item.url, "title": "SIH"})
    assert BlueskyAdapter(sky_cfg, sleep=sleep).publish(post).status == "ok"
    embed = json.loads(responses.calls[-1].request.body)["record"]["embed"]
    assert embed["$type"] == "app.bsky.embed.images"
    assert embed["images"][0]["aspectRatio"] == {"width": 1200, "height": 900}


@responses.activate
def test_bluesky_upload_failure_uses_link_card(sky_cfg, fake_env, item, sleep, tmp_path):
    responses.post(f"{SKY}/com.atproto.server.createSession", json=api("bluesky_session.json"))
    responses.post(f"{SKY}/com.atproto.repo.uploadBlob", status=400, json={"error": "InvalidRequest"})
    responses.post(f"{SKY}/com.atproto.repo.createRecord", json=api("bluesky_record.json"))
    post = Post("bluesky", f"Hi {item.url}", str(jpeg_file(tmp_path)), item.id, meta={"url": item.url, "title": "T"})
    assert BlueskyAdapter(sky_cfg, sleep=sleep).publish(post).status == "ok"
    assert json.loads(responses.calls[-1].request.body)["record"]["embed"]["$type"] == "app.bsky.embed.external"


# ---------------------------------------------------------------- whole runs


def _sheet(root: Path, image: str) -> str:
    path = root / "today.csv"
    path.write_text(
        "rank,title,url,summary,image_url,deadline,prize\n"
        f"1,Smart India Hackathon 2026,https://x.org/sih,Teams of 6.,{image},2026-12-20,\"₹1,00,000\"\n",
        encoding="utf-8",
    )
    return str(path)


def _only_discord_and_telegram(clean_env):
    for name in list(FAKE_ENV):
        if not name.startswith(("DISCORD", "TELEGRAM_BOT", "TELEGRAM_CHANNEL")):
            clean_env.delenv(name)


@responses.activate
def test_live_run_attaches_poster_everywhere_and_logs_state(root, fake_env, clean_env, session, sleep):
    _only_discord_and_telegram(clean_env)
    responses.get(POSTER, body=png(), content_type="image/png")
    responses.post(DISCORD, json=api("discord_message.json"))
    responses.post(f"{TG_BASE}/sendPhoto", json={"ok": True, "result": {"message_id": 9}})
    code = run(load_config(root), slot=1, source_file=_sheet(root, POSTER), session=session, sleep=sleep, now=NOW)
    assert code == 0
    assert multipart_has_file(responses.calls[1], "files[0]") and multipart_has_file(responses.calls[2], "photo")
    caption = re.search(rb'name="caption"\r\n\r\n(.*?)\r\n--', responses.calls[2].request.body, re.S).group(1)
    assert b"Registration closes: Sun, 20 Dec, 11:59 PM IST" in caption and len(caption.decode()) <= 1024
    state = json.loads((root / "state" / "posted_log.json").read_text(encoding="utf-8"))
    assert sorted(e["key"].split(":")[1] for e in state) == ["discord", "telegram"]


@responses.activate
def test_broken_poster_link_still_posts_text_and_exits_0(root, fake_env, clean_env, session, sleep, caplog):
    _only_discord_and_telegram(clean_env)
    caplog.set_level(logging.WARNING)
    responses.get(POSTER, status=404)
    responses.post(DISCORD, json=api("discord_message.json"))
    responses.post(f"{TG_BASE}/sendMessage", json=api("telegram_message.json"))
    code = run(load_config(root), slot=1, source_file=_sheet(root, POSTER), session=session, sleep=sleep, now=NOW)
    assert code == 0 and "posting text only" in caplog.text
    assert json.loads(responses.calls[1].request.body)["content"]  # plain JSON, no attachment


def test_publish_error_status_is_kept():
    assert PublishError("x", 403).status == 403


# ---------------------------------------------------------------- instagram image URL, crash guard, template isolation


def test_instagram_card_gets_public_url_from_card_base_url(root, clean_env, item, session, sleep, monkeypatch):
    import hack2rise_poster.runner as runner

    clean_env.setenv("CARD_BASE_URL", "https://cdn.example.org/cards/")
    monkeypatch.setattr(runner, "push_card", lambda cfg, path, sleep: None)
    post = Post("instagram", "caption", source_item_id=item.id)
    with responses.RequestsMock() as rsps:
        rsps.head(f"https://cdn.example.org/cards/{item.id}.jpg", status=200)
        assert runner.prepare_instagram(load_config(root), item, post, session, False, sleep, None, NOW) is None
    assert post.image_url == f"https://cdn.example.org/cards/{item.id}.jpg"
    with Image.open(post.image_path) as image:
        assert image.size == (1080, 1080)


def test_instagram_skips_with_a_reason_on_a_private_repo(root, clean_env, item, session, sleep):
    import hack2rise_poster.runner as runner

    clean_env.setenv("GITHUB_REPO_VISIBILITY", "private")
    clean_env.setenv("GITHUB_REPOSITORY", "owner/hack2rise-auto-poster")
    post = Post("instagram", "caption", source_item_id=item.id)
    reason = runner.prepare_instagram(load_config(root), item, post, session, False, sleep, None, NOW)
    assert reason and "repository is private" in reason


def test_cli_crash_alerts_owner_and_exits_1(root, fake_env, monkeypatch):
    import hack2rise_poster.__main__ as cli

    def boom(*args, **kwargs):
        raise RuntimeError("disk on fire")

    sent: list[str] = []
    monkeypatch.setattr(cli, "run", boom)
    monkeypatch.setattr("hack2rise_poster.notify.Notifier.send", lambda self, text: sent.append(text))
    assert cli.main(["run", "--slot", "1"]) == 1
    assert sent and "crashed" in sent[0] and "disk on fire" in sent[0]


def test_broken_template_only_affects_its_platform(root, fake_env, item, session):
    from hack2rise_poster.adapters import WhatsAppRelayAdapter
    from hack2rise_poster.ai import AIWriter
    from hack2rise_poster.render import Renderer
    from hack2rise_poster.runner import build_posts

    (root / "memory" / "templates" / "discord.j2").write_text("{{ no_such_variable }}", encoding="utf-8")
    cfg = load_config(root)
    adapters = [DiscordAdapter(cfg), TelegramAdapter(cfg), WhatsAppRelayAdapter(cfg)]
    posts = build_posts(cfg, item, 1, adapters, Renderer(cfg, NOW), AIWriter(cfg, "", session, NOW), [])
    assert posts["discord"].origin == "none" and "discord.j2 failed" in posts["discord"].problems[0]
    assert posts["telegram"].origin == "template" and not posts["telegram"].problems
