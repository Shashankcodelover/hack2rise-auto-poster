"""Short videos (YouTube Shorts / Instagram Reels): making the MP4, its metadata, uploading and publishing."""

import json
import logging
import re
import subprocess
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import requests
import responses
from conftest import FAKE_ENV, IST, NOW, api, write_config

from hack2rise_poster.adapters import InstagramReelsAdapter, YouTubeAdapter
from hack2rise_poster.adapters.youtube import TOKEN_URL, UNAUDITED, UPLOAD_URL
from hack2rise_poster.config import load_config
from hack2rise_poster.facts import build_facts
from hack2rise_poster.models import Post
from hack2rise_poster.runner import run
from hack2rise_poster.shorts import (
    DESCRIPTION_MAX_BYTES,
    TAGS_MAX,
    TITLE_MAX,
    tags_length,
    youtube_description,
    youtube_tags,
    youtube_title,
)
from hack2rise_poster.video import (
    H,
    ShortRenderer,
    VideoError,
    VideoSet,
    W,
    ffmpeg_exe,
    make_video,
    probe,
    synth_music,
)

YT_ENV = {"YT_CLIENT_ID": "123.apps.googleusercontent.com", "YT_CLIENT_SECRET": "ytSECRETclient",
          "YT_REFRESH_TOKEN": "1//ytSECRETrefresh"}
SESSION_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=abc"
DISCORD = FAKE_ENV["DISCORD_WEBHOOK_URL"] + "?wait=true"
IG = "https://graph.facebook.com/v25.0"


@pytest.fixture
def yt_env(clean_env):
    for key, value in YT_ENV.items():
        clean_env.setenv(key, value)
    return YT_ENV


@pytest.fixture
def mp4(tmp_path) -> Path:
    path = tmp_path / "short.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 8)
    return path


def make_clip(path: Path, seconds: float = 3.5, size: str = "320x180", audio: bool = True) -> Path:
    cmd = [ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
           f"testsrc2=size={size}:rate=24"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100"]
    cmd += ["-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "aac"] if audio else []
    subprocess.run([*cmd, str(path)], check=True, timeout=60)
    return path


# ---------------------------------------------------------------- music and frames


def test_music_is_seeded_sized_and_never_clips():
    one = synth_music(2.0, seed="abc", rate=8000)
    assert len(one) == 16000
    assert one == synth_music(2.0, seed="abc", rate=8000)  # same item, same track
    assert one != synth_music(2.0, seed="other", rate=8000)
    peak = max(abs(v) for v in one)
    assert 10000 < peak <= 32767 * 0.55  # about -6 dBFS: present, never distorted


def test_scene_plan(cfg, event, item):
    poster = __import__("PIL.Image", fromlist=["Image"]).new("RGB", (800, 1000), (200, 50, 50))
    with_poster = ShortRenderer(event, cfg, NOW, 15, poster=poster)
    assert [n for n, _, _ in with_poster.timeline] == ["hook", "facts", "poster", "cta"]
    assert with_poster.timeline[-1][2] == 15
    assert all(a[2] == b[1] for a, b in zip(with_poster.timeline, with_poster.timeline[1:], strict=False))
    assert [n for n, _, _ in ShortRenderer(event, cfg, NOW, 15).timeline] == ["hook", "facts", "about", "cta"]
    # no facts: the facts scene already shows the summary, so it is not repeated
    assert [n for n, _, _ in ShortRenderer(item, cfg, NOW, 15).timeline] == ["hook", "facts", "cta"]
    assert [n for n, _, _ in ShortRenderer(event, cfg, NOW, 3.5, end_card_only=True).timeline] == ["cta"]
    assert 0 < with_poster.cover_ms < 3200


def test_frames_are_full_size_and_animate(cfg, event):
    renderer = ShortRenderer(event, cfg, NOW, 15)
    first, later = renderer.frame(0), renderer.frame(1.5)
    assert first.size == later.size == (W, H) and first.mode == "RGB"
    assert first.tobytes() != later.tobytes()
    for t in (3.2, 9.0, 14.99):  # scene changes and the last frame render too
        assert renderer.frame(t).size == (W, H)


def test_countdown_always_shows_the_true_number(cfg, event, monkeypatch):
    """Any frame can become the thumbnail, so the countdown never shows a number other than the real one."""
    renderer = ShortRenderer(event, cfg, NOW, 15)
    assert renderer.days == 8  # Sat 12 Dec -> Sun 20 Dec
    shown: list[int] = []
    original = renderer._count_sprite
    monkeypatch.setattr(renderer, "_count_sprite", lambda value: shown.append(value) or original(value))
    for n in range(0, 100, 5):
        renderer.frame(n / 30)
    assert shown and set(shown) == {8}


def test_closed_or_far_deadline_has_no_countdown(cfg, event):
    far = replace(event, deadline=datetime(2027, 6, 1, tzinfo=IST))
    assert ShortRenderer(far, cfg, NOW, 15).days is None  # 100+ days: the badge shows the date instead


# ---------------------------------------------------------------- encoding


def test_generated_short_is_a_valid_vertical_mp4(cfg, event, tmp_path):
    video = make_video(event, cfg, tmp_path / "out" / "short.mp4", now=NOW, seconds=4)
    assert video.source == "generated" and video.path.is_file() and video.size_bytes > 10_000
    info = probe(video.path)
    assert (info.width, info.height) == (1080, 1920) and info.has_audio
    assert abs(info.duration - 4) < 0.25
    head = video.path.read_bytes()[:64]
    assert b"ftyp" in head  # +faststart writes the index first, ready for streaming uploads


def test_music_none_gives_a_silent_track(root, event, tmp_path):
    write_config(root, {"video": {"music": "none"}})
    video = make_video(event, load_config(root), tmp_path / "silent.mp4", now=NOW, seconds=3)
    assert probe(video.path).has_audio  # a silent AAC track: some apps reject videos without audio


@responses.activate
def test_team_clip_is_improved_and_ends_with_the_card(cfg, event, tmp_path, session):
    clip = make_clip(tmp_path / "clip.mp4", seconds=3.5)
    url = "https://drive.example.org/clip.mp4"
    responses.get(url, body=clip.read_bytes(), content_type="video/mp4")
    video = make_video(replace(event, video_url=url), cfg, tmp_path / "team.mp4", session=session, now=NOW)
    assert video.source == "clip"
    info = probe(video.path)
    assert (info.width, info.height) == (1080, 1920) and info.has_audio
    assert abs(info.duration - (3.5 + 3.5)) < 0.4  # clip + end card


@responses.activate
def test_silent_portrait_clip_gets_music(cfg, event, tmp_path, session):
    clip = make_clip(tmp_path / "portrait.mp4", seconds=3.2, size="180x320", audio=False)
    url = "https://drive.example.org/portrait.mp4"
    responses.get(url, body=clip.read_bytes(), content_type="application/octet-stream")
    video = make_video(replace(event, video_url=url), cfg, tmp_path / "p.mp4", session=session, now=NOW)
    assert video.source == "clip" and probe(video.path).has_audio


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"status": 404}, "HTTP 404"),
        ({"body": "<html>sign in</html>", "content_type": "text/html"}, "web page"),
        ({"body": b"not a video", "content_type": "video/mp4"}, "not a video file"),
    ],
)
def test_unusable_clip_falls_back_to_the_generated_short(cfg, event, tmp_path, session, caplog, kwargs, why):
    caplog.set_level(logging.WARNING)
    url = "https://drive.example.org/bad.mp4"
    with responses.RequestsMock() as rsps:
        rsps.get(url, **kwargs)
        video = make_video(replace(event, video_url=url), cfg, tmp_path / "f.mp4", session=session, now=NOW, seconds=3)
    assert video.source == "generated" and why in caplog.text


def test_too_short_clip_is_refused(cfg, event, tmp_path, session):
    clip = make_clip(tmp_path / "blink.mp4", seconds=1.0)
    with responses.RequestsMock() as rsps:
        rsps.get("https://x.org/blink.mp4", body=clip.read_bytes(), content_type="video/mp4")
        from hack2rise_poster.video import _improve_clip

        with pytest.raises(VideoError, match="at least 3 s"):
            _improve_clip(replace(event, video_url="https://x.org/blink.mp4"), cfg, session, NOW,
                          tmp_path / "o.mp4", tmp_path, 120)


def test_probe_reads_ffmpeg_report(monkeypatch, tmp_path):
    report = (
        "Input #0, mov,mp4, from 'x.mp4':\n  Duration: 00:01:02.50, start: 0.000000, bitrate: 900 kb/s\n"
        "  Stream #0:0[0x1](und): Video: h264 (High), yuv420p(tv), 1920x1080 [SAR 1:1 DAR 16:9], 30 fps\n"
        "      Side data:\n        displaymatrix: rotation of -90.00 degrees\n"
        "  Stream #0:1[0x2](und): Audio: aac (LC), 48000 Hz, stereo\n"
    )

    class Done:
        stderr = report
        returncode = 1

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done())
    info = probe(tmp_path / "x.mp4", exe="ffmpeg")
    assert info.duration == 62.5 and (info.width, info.height) == (1080, 1920) and info.has_audio


# ---------------------------------------------------------------- YouTube metadata


def test_title_keeps_facts_within_100_characters(event):
    facts = build_facts(event, NOW, IST)
    title = youtube_title(event, facts)
    assert title.startswith("Smart India Hackathon 2026") and "Closes Sun, 20 Dec" in title
    assert len(title) <= TITLE_MAX
    long = replace(event, title="A " * 80 + "<script>")
    cut = youtube_title(long, facts)
    assert len(cut) <= TITLE_MAX and "<" not in cut and cut.endswith("…")


def test_tags_fit_youtube_limit_and_have_no_duplicates(event, item):
    facts = build_facts(event, NOW, IST)
    tags = youtube_tags(event, facts, "Hack2Rise")
    assert tags[0] == "Hack2Rise" and "SIH2026" in tags and "hackathon Bengaluru" in tags
    assert "offline hackathon" in tags and "Ministry of Education" in tags
    assert len({t.lower() for t in tags}) == len(tags)
    assert tags_length(tags) <= TAGS_MAX and all("," not in t and "<" not in t for t in tags)
    many = replace(event, hashtags=[f"tag{n}longerwordhere" for n in range(60)])
    assert tags_length(youtube_tags(many, facts, "Hack2Rise")) <= TAGS_MAX
    news = youtube_tags(item, build_facts(item, NOW, IST), "Hack2Rise")
    assert "hackathon" not in news  # not an event: no event search terms
    assert all(len(t) <= 60 and not t.endswith(("ope", " ")) for t in tags)


def test_description_rules():
    text = youtube_description("Line <b>one</b>\n\n#Hack2Rise #SIH2026")
    assert "<" not in text and ">" not in text and text.endswith("#Hack2Rise #SIH2026 #Shorts")
    assert youtube_description(text) == text  # #Shorts is added once
    assert youtube_description("No tags here").endswith("\n\n#Shorts")
    huge = youtube_description("₹" * 4000)
    assert len(huge.encode("utf-8")) <= DESCRIPTION_MAX_BYTES


# ---------------------------------------------------------------- YouTube upload


def yt_post(item, path: Path) -> Post:
    return Post(platform="youtube", text="Description\n\n#Hack2Rise #Shorts", source_item_id=item.id,
                video_path=str(path), video_title="Title | Closes Sun, 20 Dec", video_tags=["Hack2Rise", "hackathon"])


def mock_token(rsps, status=200, payload=None):
    rsps.post(TOKEN_URL, status=status, json=payload or {"access_token": "ya29.ACCESS", "expires_in": 3599})


def mock_session(rsps):
    rsps.post(UPLOAD_URL, status=200, headers={"Location": SESSION_URL}, json={})


def test_youtube_resumable_upload(cfg, yt_env, item, mp4, sleep):
    with responses.RequestsMock() as rsps:
        mock_token(rsps)
        mock_session(rsps)
        rsps.put(SESSION_URL, json={"id": "vid123", "status": {"privacyStatus": "public", "uploadStatus": "uploaded"}})
        result = YouTubeAdapter(cfg, sleep=sleep).publish(yt_post(item, mp4))
        token, start, put = (c.request for c in rsps.calls)
    assert result.status == "ok" and result.post_id == "https://youtube.com/shorts/vid123"
    assert parse_qs(token.body)["grant_type"] == ["refresh_token"]
    assert parse_qs(urlparse(start.url).query)["part"] == ["snippet,status"]
    assert start.headers["Authorization"] == "Bearer ya29.ACCESS"
    assert start.headers["X-Upload-Content-Length"] == str(mp4.stat().st_size)
    meta = json.loads(start.body)
    assert meta["snippet"] == {
        "title": "Title | Closes Sun, 20 Dec", "description": "Description\n\n#Hack2Rise #Shorts",
        "tags": ["Hack2Rise", "hackathon"], "categoryId": "28", "defaultLanguage": "en", "defaultAudioLanguage": "en",
    }
    assert meta["status"]["privacyStatus"] == "public" and meta["status"]["selfDeclaredMadeForKids"] is False
    body = put.body.read() if hasattr(put.body, "read") else put.body
    assert body == mp4.read_bytes() and put.headers["Content-Type"] == "video/mp4"


def test_youtube_resumes_after_a_dropped_connection(cfg, yt_env, item, mp4, sleep, sleeps):
    size = mp4.stat().st_size
    calls: list[dict] = []

    def put(request):
        calls.append(dict(request.headers))
        if len(calls) == 1:
            raise requests.ConnectionError("connection reset by peer")
        if request.headers.get("Content-Range") == f"bytes */{size}":
            return 308, {"Range": "bytes=0-999"}, ""
        return 201, {}, json.dumps({"id": "vid9", "status": {"privacyStatus": "public"}})

    with responses.RequestsMock() as rsps:
        mock_token(rsps)
        mock_session(rsps)
        rsps.add_callback(responses.PUT, SESSION_URL, callback=put)
        result = YouTubeAdapter(cfg, sleep=sleep).publish(yt_post(item, mp4))
    assert result.status == "ok" and result.post_id.endswith("vid9")
    assert calls[1]["Content-Range"] == f"bytes */{size}"  # asked how much arrived
    assert calls[2]["Content-Range"] == f"bytes 1000-{size - 1}/{size}"  # and sent only the rest
    assert sleeps == [2.0]


def test_youtube_status_check_can_find_the_upload_complete(cfg, yt_env, item, mp4, sleep):
    responses_seen = iter([requests.ConnectionError("timed out"), (200, {}, json.dumps({"id": "done1"}))])

    def put(request):
        nxt = next(responses_seen)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    with responses.RequestsMock() as rsps:
        mock_token(rsps)
        mock_session(rsps)
        rsps.add_callback(responses.PUT, SESSION_URL, callback=put)
        result = YouTubeAdapter(cfg, sleep=sleep).publish(yt_post(item, mp4))
    assert result.status == "ok" and result.post_id.endswith("done1")  # never uploaded a second time


def test_youtube_private_lock_is_reported(cfg, yt_env, item, mp4, sleep):
    with responses.RequestsMock() as rsps:
        mock_token(rsps)
        mock_session(rsps)
        rsps.put(SESSION_URL, json={"id": "v2", "status": {"privacyStatus": "private"}})
        result = YouTubeAdapter(cfg, sleep=sleep).publish(yt_post(item, mp4))
    assert result.status == "ok" and UNAUDITED in result.post_id


@pytest.mark.parametrize(
    ("where", "status", "payload", "expected"),
    [
        ("token", 400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
         "In production"),
        ("token", 401, {"error": "invalid_client"}, "Desktop app"),
        ("start", 403, {"error": {"errors": [{"reason": "quotaExceeded"}], "code": 403}}, "quota is used up"),
        ("start", 401, {"error": {"errors": [{"reason": "youtubeSignupRequired"}]}}, "no YouTube channel"),
        ("put", 400, {"error": {"errors": [{"reason": "uploadLimitExceeded"}]}}, "daily upload limit"),
    ],
)
def test_youtube_errors_explain_the_fix(cfg, yt_env, item, mp4, sleep, where, status, payload, expected):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        mock_token(rsps, status if where == "token" else 200, payload if where == "token" else None)
        if where == "start":
            rsps.post(UPLOAD_URL, status=status, json=payload)
        else:
            mock_session(rsps)
        rsps.put(SESSION_URL, status=status, json=payload)
        result = YouTubeAdapter(cfg, sleep=sleep).publish(yt_post(item, mp4))
    assert result.status == "failed" and expected in result.error
    assert YT_ENV["YT_REFRESH_TOKEN"] not in result.error and YT_ENV["YT_CLIENT_SECRET"] not in result.error


def test_youtube_without_video_fails_cleanly(cfg, yt_env, item):
    result = YouTubeAdapter(cfg).publish(Post(platform="youtube", text="x", video_path="/nope.mp4"))
    assert result.status == "failed" and "no video file" in result.error


def test_youtube_check_credentials(cfg, yt_env):
    with responses.RequestsMock() as rsps:
        mock_token(rsps)
        rsps.get("https://www.googleapis.com/youtube/v3/channels",
                 json={"items": [{"snippet": {"title": "Hack2Rise"}}]})
        ok, message = YouTubeAdapter(cfg).check_credentials()
    assert ok and "channel: Hack2Rise" in message and "audit" in message
    with responses.RequestsMock() as rsps:
        mock_token(rsps)
        rsps.get("https://www.googleapis.com/youtube/v3/channels", status=403,
                 json={"error": {"errors": [{"reason": "insufficientPermissions"}]}})
        ok, message = YouTubeAdapter(cfg).check_credentials()
    assert ok and "upload rights" in message


# ---------------------------------------------------------------- Instagram Reels


def reel_post(item, path: Path) -> Post:
    return Post(platform="instagram_reels", text="Reel caption #Hack2Rise", source_item_id=item.id,
                video_path=str(path), cover_ms=1800)


def test_reels_resumable_upload_then_publish(cfg, fake_env, item, mp4, sleep, sleeps):
    user = FAKE_ENV["IG_USER_ID"]
    upload = "https://rupload.facebook.com/ig-api-upload/v25.0/c77"
    with responses.RequestsMock() as rsps:
        rsps.post(f"{IG}/{user}/media", json={"id": "c77", "uri": upload})
        rsps.post(upload, json={"success": True, "message": "Upload successful."})
        rsps.get(f"{IG}/c77", json={"status_code": "IN_PROGRESS"})
        rsps.get(f"{IG}/c77", json={"status_code": "FINISHED"})
        rsps.post(f"{IG}/{user}/media_publish", json=api("instagram_publish.json"))
        result = InstagramReelsAdapter(cfg, sleep=sleep).publish(reel_post(item, mp4))
        create, sent = rsps.calls[0].request, rsps.calls[1].request
    assert result.status == "ok" and result.post_id == "17890000000000999"
    form = parse_qs(create.body)
    assert form["media_type"] == ["REELS"] and form["upload_type"] == ["resumable"]
    assert form["share_to_feed"] == ["true"] and form["thumb_offset"] == ["1800"]
    assert form["caption"] == ["Reel caption #Hack2Rise"]
    assert sent.headers["Authorization"] == f"OAuth {FAKE_ENV['IG_ACCESS_TOKEN']}"
    assert sent.headers["offset"] == "0" and sent.headers["file_size"] == str(mp4.stat().st_size)
    assert sent.body == mp4.read_bytes()
    assert sleeps == [5.0]


def test_reels_processing_error_is_explained(cfg, fake_env, item, mp4, sleep):
    user = FAKE_ENV["IG_USER_ID"]
    with responses.RequestsMock() as rsps:
        rsps.post(f"{IG}/{user}/media", json={"id": "c8"})
        rsps.post("https://rupload.facebook.com/ig-api-upload/v25.0/c8", json={"success": True})
        rsps.get(f"{IG}/c8", json={"status_code": "ERROR", "status": "Error: 2207026"})
        result = InstagramReelsAdapter(cfg, sleep=sleep).publish(reel_post(item, mp4))
    assert result.status == "failed" and "MP4 (H.264 video, AAC audio)" in result.error


def test_reels_uses_the_image_posts_api_settings(root, fake_env, clean_env):
    write_config(root, {"platforms": {"instagram": {"api_host": "graph.instagram.com", "api_version": "v26.0"}}})
    assert InstagramReelsAdapter(load_config(root)).base_url() == "https://graph.instagram.com/v26.0"
    clean_env.setenv("IG_API_VERSION", "v27.0")
    assert InstagramReelsAdapter(load_config(root)).base_url().endswith("/v27.0")


# ---------------------------------------------------------------- the run


SHEET = (
    "rank,title,url,summary,Last Date,Mode,City,Team Size,Prize Pool,Organiser,hashtags\n"
    "1,Smart India Hackathon 2026,https://hack2rise.tech/hackathons/sih-2026,Teams of 6.,20/12/2026,Offline,"
    "Bengaluru,6,\"₹1,00,000\",Ministry of Education,SIH2026\n"
)


@pytest.fixture
def video_root(root, clean_env, yt_env):
    clean_env.setenv("DISCORD_WEBHOOK_URL", FAKE_ENV["DISCORD_WEBHOOK_URL"])
    write_config(root, {"platforms": {"youtube": {"enabled": True}}})
    (root / "sheet.csv").write_text(SHEET, encoding="utf-8")
    return root


def test_run_makes_one_video_and_uploads_it(video_root, session, sleep, monkeypatch):
    made: list[Path] = []

    def fake_make(item, cfg, out, **kwargs):
        out.write_bytes(b"fake mp4 bytes")
        made.append(out)
        return VideoSet(out, 15.0, "generated", 1800, out.stat().st_size)

    monkeypatch.setattr("hack2rise_poster.runner.make_video", fake_make)
    with responses.RequestsMock() as rsps:
        rsps.post(DISCORD, json=api("discord_message.json"))
        mock_token(rsps)
        mock_session(rsps)
        rsps.put(SESSION_URL, json={"id": "abc", "status": {"privacyStatus": "public"}})
        code = run(load_config(video_root), slot=1, source_file=str(video_root / "sheet.csv"), session=session,
                   sleep=sleep, now=NOW)
        start = next(c.request for c in rsps.calls if c.request.url.startswith(UPLOAD_URL))
    assert code == 0 and len(made) == 1
    meta = json.loads(start.body)
    assert meta["snippet"]["title"] == "Smart India Hackathon 2026 | Closes Sun, 20 Dec | Prize ₹1,00,000"
    assert "SIH2026" in meta["snippet"]["tags"] and meta["snippet"]["description"].rstrip().endswith("#Shorts")
    assert "https://hack2rise.tech/hackathons/sih-2026" in meta["snippet"]["description"]
    log = json.loads((video_root / "state" / "posted_log.json").read_text(encoding="utf-8"))
    assert {e["key"].split(":")[1] for e in log} == {"discord", "youtube"}


def test_video_failure_only_fails_the_video_platforms(video_root, session, sleep, monkeypatch):
    def broken(*args, **kwargs):
        raise VideoError("ffmpeg failed (exit 1): no space left on device")

    monkeypatch.setattr("hack2rise_poster.runner.make_video", broken)
    with responses.RequestsMock() as rsps:
        rsps.post(DISCORD, json=api("discord_message.json"))
        code = run(load_config(video_root), slot=1, source_file=str(video_root / "sheet.csv"), session=session,
                   sleep=sleep, now=NOW)
    assert code == 0
    log = json.loads((video_root / "state" / "posted_log.json").read_text(encoding="utf-8"))
    assert [e["key"].split(":")[1] for e in log] == ["discord"]  # youtube stays unposted: the next run retries


def test_dry_run_never_makes_the_video(video_root, session, sleep, monkeypatch, caplog):
    monkeypatch.setattr("hack2rise_poster.runner.make_video", lambda *a, **k: pytest.fail("video made in dry run"))
    caplog.set_level(logging.INFO)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        code = run(load_config(video_root), slot=1, dry_run=True, source_file=str(video_root / "sheet.csv"),
                   session=session, sleep=sleep, now=NOW)
        assert len(rsps.calls) == 0
    assert code == 0 and "[dry-run] youtube payload" in caplog.text and "#Shorts" in caplog.text


# ---------------------------------------------------------------- sign-in helper and preview


def test_youtube_auth_flow_end_to_end():
    from hack2rise_poster.youtube_auth import get_refresh_token

    def browser(url: str):
        query = parse_qs(urlparse(url).query)
        assert query["access_type"] == ["offline"] and query["code_challenge_method"] == ["S256"]
        assert "youtube.upload" in query["scope"][0]
        redirect = query["redirect_uri"][0]
        assert re.match(r"^http://127\.0\.0\.1:\d+$", redirect)
        reply = f"{redirect}/?code=4/abc&state={query['state'][0]}&scope=x"
        threading.Thread(target=lambda: requests.get(reply, timeout=10, proxies={"http": None}), daemon=True).start()

    with responses.RequestsMock() as rsps:
        rsps.add_passthru("http://127.0.0.1")
        rsps.post(TOKEN_URL, json={"refresh_token": "1//new", "scope": "https://www.googleapis.com/auth/youtube.upload"})
        token = get_refresh_token("cid", "csecret", open_browser=browser, say=lambda _: None, timeout=20)
        sent = parse_qs(rsps.calls[-1].request.body)
    assert token == "1//new"
    assert sent["grant_type"] == ["authorization_code"] and sent["code"] == ["4/abc"] and sent["code_verifier"]


def test_youtube_auth_rejects_a_wrong_state():
    from hack2rise_poster.youtube_auth import AuthError, get_refresh_token

    def browser(url: str):
        redirect = parse_qs(urlparse(url).query)["redirect_uri"][0]
        threading.Thread(target=lambda: requests.get(f"{redirect}/?code=x&state=forged", timeout=10,
                                                     proxies={"http": None}), daemon=True).start()

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add_passthru("http://127.0.0.1")
        with pytest.raises(AuthError, match="state mismatch"):
            get_refresh_token("cid", "csecret", open_browser=browser, say=lambda _: None, timeout=20)


def test_preview_shows_the_video_and_youtube_metadata(root, monkeypatch):
    write_config(root, {"platforms": {"youtube": {"enabled": True}}})
    (root / "sheet.csv").write_text(SHEET, encoding="utf-8")

    def fake_make(item, cfg, out, **kwargs):
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"x" * 2048)
        return VideoSet(out, 15.0, "generated", 1800, 2048)

    monkeypatch.setattr("hack2rise_poster.video.make_video", fake_make)
    monkeypatch.setattr("hack2rise_poster.video.poster_for_video", lambda *a, **k: None)
    from hack2rise_poster.preview import build_preview

    page = build_preview(load_config(root), root / "preview", source_file=str(root / "sheet.csv"), now=NOW)
    text = page.read_text(encoding="utf-8")
    assert '<video src="videos/slot1.mp4"' in text and "generated from the event facts" in text
    assert "TITLE: Smart India Hackathon 2026 | Closes Sun, 20 Dec" in text and "#Shorts" in text
    assert (root / "preview" / "videos" / "slot1.mp4").is_file()


def test_check_lists_ffmpeg_when_a_video_platform_is_on(root, capsys):
    write_config(root, {"platforms": {"youtube": {"enabled": True}}})
    from hack2rise_poster.__main__ import cmd_test_credentials

    with responses.RequestsMock(assert_all_requests_are_fired=False):
        cmd_test_credentials(load_config(root))
    out = capsys.readouterr().out
    assert re.search(r"video\s+OK\s+ffmpeg version", out)
