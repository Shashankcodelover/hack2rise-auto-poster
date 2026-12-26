import json
import logging
import re

import pytest
import responses
from conftest import ALL_ON, FAKE_ENV, FIXTURES, NOW, api, write_config

from hack2rise_poster.adapters.whatsapp_relay import WhatsAppRelayAdapter, share_link
from hack2rise_poster.config import SECRET_NAMES, load_config, redact
from hack2rise_poster.render import Renderer
from hack2rise_poster.runner import run
from hack2rise_poster.sources import parse_rss

FEED = str(FIXTURES / "sample_feed.xml")
TG = f"https://api.telegram.org/bot{FAKE_ENV['TELEGRAM_BOT_TOKEN']}/sendMessage"
DISCORD = FAKE_ENV["DISCORD_WEBHOOK_URL"] + "?wait=true"
ALL = (
    "discord", "telegram", "linkedin", "instagram", "bluesky", "mastodon", "youtube", "instagram_reels", "whatsapp",
)


@pytest.fixture
def summary(root, clean_env):
    path = root / "summary.md"
    clean_env.setenv("GITHUB_STEP_SUMMARY", str(path))
    return path


def statuses(summary_path) -> dict[str, str]:
    rows = {}
    for line in summary_path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\| (\w+) \| \S+ (\w+) \|", line)
        if match:
            rows[match.group(1)] = match.group(2)
    return rows


def logged_state(root):
    return json.loads((root / "state" / "posted_log.json").read_text(encoding="utf-8"))


def test_dry_run_all_platforms_zero_http(root, fake_env, session, sleep, caplog):
    write_config(root, ALL_ON)
    cfg = load_config(root)
    caplog.set_level(logging.INFO)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        code = run(cfg, slot=1, dry_run=True, source_file=FEED, session=session, sleep=sleep, now=NOW)
        assert len(rsps.calls) == 0
    assert code == 0
    for platform in ALL:
        assert f"[dry-run] {platform} payload" in caplog.text
    item = parse_rss((FIXTURES / "sample_feed.xml").read_bytes())[0]
    whatsapp_text = Renderer(cfg, NOW).render_fitted("whatsapp", item, 1500)
    assert share_link(whatsapp_text) in caplog.text
    assert "%0A" in share_link(whatsapp_text) and " " not in share_link(whatsapp_text)
    assert logged_state(root) == []  # dry run never writes state
    assert (root / "docs" / "cards" / f"{item.id}.jpg").is_file()


def test_dry_run_with_zero_credentials_and_no_source(root, session, sleep, caplog):
    caplog.set_level(logging.INFO)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        code = run(load_config(root), slot=2, dry_run=True, session=session, sleep=sleep, now=NOW)
        assert len(rsps.calls) == 0
    assert code == 0
    assert "[dry-run] discord payload" in caplog.text and "[dry-run] whatsapp payload" in caplog.text


def test_missing_credentials_every_adapter_skipped(root, summary, session, sleep):
    write_config(root, ALL_ON)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        code = run(load_config(root), slot=1, source_file=FEED, session=session, sleep=sleep, now=NOW)
        assert len(rsps.calls) == 0
    assert code == 0
    rows = statuses(summary)
    assert set(rows) == {*ALL, "x"} and set(rows.values()) == {"skipped"}


def telegram_router(sent: list[dict]):
    def callback(request):
        sent.append(json.loads(request.body))
        return 200, {}, json.dumps(api("telegram_message.json"))

    return callback


def test_platform_isolation_linkedin_fails_others_succeed(root, fake_env, summary, session, sleep):
    write_config(root, {"platforms": {"linkedin": {"enabled": True}}})
    sent: list[dict] = []
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.post(DISCORD, json=api("discord_message.json"))
        rsps.add_callback(responses.POST, TG, callback=telegram_router(sent))
        rsps.post("https://api.linkedin.com/rest/posts", status=401, json={"message": "expired"})
        code = run(load_config(root), slot=1, source_file=FEED, session=session, sleep=sleep, now=NOW)
    assert code == 0
    rows = statuses(summary)
    assert rows["discord"] == "ok" and rows["telegram"] == "ok" and rows["whatsapp"] == "ok"
    assert rows["linkedin"] == "failed"
    alerts = [m for m in sent if m["chat_id"] == "987654321" and "failed" in m["text"]]
    assert len(alerts) == 1 and "linkedin" in alerts[0]["text"]
    assert "linkedinSECRETtoken123" not in alerts[0]["text"]
    keys = {e["key"].split(":")[1] for e in logged_state(root)}
    assert keys == {"discord", "telegram", "whatsapp"}


def test_second_run_posts_nothing(root, fake_env, session, sleep, clean_env):
    for name in list(FAKE_ENV):
        if not name.startswith("DISCORD"):
            clean_env.delenv(name)
    sheet = root / "three.csv"
    sheet.write_text(
        "rank,title,url,summary,image_url\n"
        "1,One,https://x.org/1,first,\n2,Two,https://x.org/2,second,\n3,Three,https://x.org/3,third,\n",
        encoding="utf-8",
    )
    cfg = load_config(root)
    with responses.RequestsMock() as rsps:
        rsps.post(DISCORD, json=api("discord_message.json"))
        assert run(cfg, slot=1, source_file=str(sheet), session=session, sleep=sleep, now=NOW) == 0
        assert len(rsps.calls) == 1
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        assert run(cfg, slot=1, source_file=str(sheet), session=session, sleep=sleep, now=NOW) == 0
        assert len(rsps.calls) == 0
    assert len(logged_state(root)) == 1


def test_crash_after_two_platforms_keeps_their_log(root, fake_env, session, sleep, monkeypatch):
    def explode(self, post):
        raise KeyboardInterrupt

    monkeypatch.setattr(WhatsAppRelayAdapter, "publish", explode)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.post(DISCORD, json=api("discord_message.json"))
        rsps.post(TG, json=api("telegram_message.json"))
        with pytest.raises(KeyboardInterrupt):
            run(load_config(root), slot=1, source_file=FEED, session=session, sleep=sleep, now=NOW)
    keys = sorted(e["key"].split(":")[1] for e in logged_state(root))
    assert keys == ["discord", "telegram"]


def test_all_attempted_failing_exits_1(root, fake_env, session, sleep, clean_env):
    clean_env.delenv("TELEGRAM_BOT_TOKEN")
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.post(DISCORD, status=403, json={"message": "Unknown Webhook"})
        assert run(load_config(root), slot=1, source_file=FEED, session=session, sleep=sleep, now=NOW) == 1


def test_source_failure_alerts_owner_and_exits_1(root, fake_env, session, sleep, clean_env):
    clean_env.setenv("SOURCE_URL", "https://example.org/feed.xml")
    sent: list[dict] = []
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.get("https://example.org/feed.xml", status=500)
        rsps.add_callback(responses.POST, TG, callback=telegram_router(sent))
        assert run(load_config(root), slot=1, session=session, sleep=sleep, now=NOW) == 1
    assert sent and "Source failed" in sent[0]["text"]


def test_secrets_never_logged(root, fake_env, summary, session, sleep, caplog, clean_env):
    clean_env.setenv("GEMINI_API_KEY", "gemSECRETkey1234567890")
    write_config(root, {"platforms": {"linkedin": {"enabled": True}, "mastodon": {"enabled": True}}})
    caplog.set_level(logging.DEBUG)
    leak = " ".join(FAKE_ENV[n] for n in SECRET_NAMES if n in FAKE_ENV)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.post(re.compile(r"https://generativelanguage\.googleapis\.com/.*"), status=500, body=f"echo {leak}")
        rsps.post(DISCORD, status=400, body=f"bad request {leak}")
        rsps.post(TG, status=400, json={"ok": False, "description": f"oops {leak}"})
        rsps.post("https://api.linkedin.com/rest/posts", status=401, body=f"token {leak}")
        rsps.post("https://mastodon.social/api/v1/statuses", status=422, body=f"no {leak}")
        run(load_config(root), slot=1, source_file=FEED, session=session, sleep=sleep, now=NOW)
    captured = caplog.text + summary.read_text(encoding="utf-8")
    for name in (*SECRET_NAMES, "GEMINI_API_KEY"):
        value = FAKE_ENV.get(name) or ("gemSECRETkey1234567890" if name == "GEMINI_API_KEY" else None)
        if value:
            assert value not in captured, f"{name} leaked"


def test_redact_patterns(clean_env):
    assert redact("https://api.telegram.org/bot123456789:AAabcdefghijklmnopqrstuvwxyz/sendMessage") == (
        "https://api.telegram.org/bot***/sendMessage"
    )
    assert "zzz" not in redact("GET /x?fields=id&access_token=zzz&b=1")
    assert redact("Authorization: Bearer abc.def") == "Authorization: Bearer ***"
