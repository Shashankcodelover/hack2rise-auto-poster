"""Regression tests for failures that used to look like success, or that could stop or repeat posts."""

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
import requests
import responses
from conftest import FAKE_ENV, IST, NOW, api, load_workflow, write_config
from PIL import Image

import hack2rise_poster.ai as ai
from hack2rise_poster.__main__ import _check_links, cmd_health, dead_link
from hack2rise_poster.adapters.base import request_with_retry
from hack2rise_poster.card import _flatten, save_jpeg_under
from hack2rise_poster.config import load_config
from hack2rise_poster.facts import is_closed, parse_when
from hack2rise_poster.runner import run
from hack2rise_poster.sources import normalize_sheet_url
from hack2rise_poster.state import State
from hack2rise_poster.validate import invented_facts

TG = f"https://api.telegram.org/bot{FAKE_ENV['TELEGRAM_BOT_TOKEN']}/sendMessage"
DISCORD = FAKE_ENV["DISCORD_WEBHOOK_URL"]
LINKEDIN = "https://api.linkedin.com/rest/posts"


@pytest.fixture
def sheet(root):
    path = root / "events.csv"
    rows = [f"{n},Event {n},https://x.org/{n}" for n in range(1, 11)]
    path.write_text("rank,title,url\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def sent():
    return []


@pytest.fixture
def net(sent):
    def telegram(request):
        sent.append(json.loads(request.body))
        return 200, {}, json.dumps(api("telegram_message.json"))

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add_callback(responses.POST, TG, callback=telegram)
        yield rsps


def posted(root) -> dict[str, int]:
    counts: dict[str, int] = {}
    keys = [e["key"] for e in json.loads((root / "state" / "posted_log.json").read_text(encoding="utf-8"))]
    assert len(keys) == len(set(keys)), "an event was posted twice"
    for key in keys:
        platform = key.split(":")[1]
        counts[platform] = counts.get(platform, 0) + 1
    return counts


def test_one_dead_platform_never_stops_the_others(root, fake_env, session, sleep, sheet, net):
    write_config(root, {"platforms": {"linkedin": {"enabled": True}}})
    net.post(DISCORD, json=api("discord_message.json"))
    net.post(LINKEDIN, status=401, json={"message": "expired"})
    for day in range(3):
        for slot in (1, 2, 3):
            now = NOW + timedelta(days=day)
            run(load_config(root), slot=slot, source_file=str(sheet), session=session, sleep=sleep, now=now)
    assert posted(root) == {"discord": 9, "telegram": 9, "whatsapp": 9}
    # token renewed: LinkedIn starts at the top of the list, the others carry on
    net.replace(responses.POST, LINKEDIN, status=201, headers={"x-restli-id": "urn:li:share:1"})
    run(load_config(root), slot=1, source_file=str(sheet), session=session, sleep=sleep, now=NOW)
    assert posted(root) == {"discord": 10, "telegram": 10, "whatsapp": 10, "linkedin": 1}


def test_missed_slot_is_picked_up_later_the_same_day(root, fake_env, session, sleep, net):
    path = root / "one.csv"
    path.write_text("rank,title,url\n1,Only,https://x.org/1\n", encoding="utf-8")
    net.post(DISCORD, json=api("discord_message.json"))
    run(load_config(root), slot=2, source_file=str(path), session=session, sleep=sleep, now=NOW)
    assert posted(root)["discord"] == 1


def test_state_is_saved_after_every_post(root, fake_env, session, sleep, sheet, net):
    seen = []

    def discord(request):
        return 200, {}, json.dumps(api("discord_message.json"))

    def telegram(request):  # by now Discord's post must already be on disk
        seen.append(posted(root))
        return 200, {}, json.dumps(api("telegram_message.json"))

    net.add_callback(responses.POST, DISCORD, callback=discord)
    net.remove(responses.POST, TG)
    net.add_callback(responses.POST, TG, callback=telegram)
    run(load_config(root), slot=1, source_file=str(sheet), session=session, sleep=sleep, now=NOW)
    assert seen[0] == {"discord": 1}


def test_empty_sheet_tells_the_owner_once_a_day(root, fake_env, session, sleep, net, sent, clean_env, capsys):
    clean_env.setenv("GITHUB_ACTIONS", "true")
    path = root / "old.csv"
    path.write_text("rank,title,url,deadline\n1,Old,https://x.org/1,1 Dec 2026\n", encoding="utf-8")
    for slot in (1, 2, 3):
        assert run(load_config(root), slot=slot, source_file=str(path), session=session, sleep=sleep, now=NOW) == 0
    assert len(sent) == 1 and "Nothing left to post" in sent[0]["text"]
    assert capsys.readouterr().out.count("::warning::Nothing to post") == 3


def test_run_with_no_platform_ready_is_flagged(root, session, sleep, sheet, clean_env, capsys):
    clean_env.setenv("GITHUB_ACTIONS", "true")
    assert run(load_config(root), slot=1, source_file=str(sheet), session=session, sleep=sleep, now=NOW) == 0
    assert "::warning::Nothing was posted: no platform is ready" in capsys.readouterr().out


def test_instagram_image_problem_alerts_the_owner(root, fake_env, session, sleep, sheet, net, sent, clean_env):
    write_config(root, {"platforms": {"instagram": {"enabled": True}}})
    clean_env.setenv("GITHUB_REPO_VISIBILITY", "private")
    code = run(load_config(root), slot=1, platforms="instagram", source_file=str(sheet), session=session,
               sleep=sleep, now=NOW)
    assert code == 1
    assert len(sent) == 1 and "repository is private" in sent[0]["text"]


@pytest.mark.parametrize("mode", ["P", "CMYK", "L", "I;16", "1", "RGBA", "LA"])
def test_every_poster_colour_mode_becomes_a_jpeg(tmp_path, mode):
    path = tmp_path / "poster.jpg"
    save_jpeg_under(_flatten(Image.new(mode, (300, 200))), path, 1_000_000, 2048)
    with Image.open(path) as saved:
        assert saved.format == "JPEG" and saved.mode == "RGB"


def test_scaled_amount_needs_the_scale_in_the_source(item):
    assert invented_facts("Win ₹6 lakh", item)  # "Teams of 6" is not a prize
    assert not invented_facts("Win ₹1 lakh", item)  # ₹1,00,000
    assert not invented_facts("Win ₹2.5 lakh", replace(item, prize="2.5 lakh"))


def test_utc_deadline_uses_the_indian_date(item):
    deadline = parse_when("2026-12-20T18:30:00Z", IST)
    assert (deadline.day, deadline.hour) == (21, 0)
    assert not invented_facts("Closes 21 Dec", replace(item, deadline=deadline))


def test_finished_event_without_deadline_is_closed(item):
    event = replace(item, event_date=datetime(2026, 12, 12, tzinfo=IST), event_text="12 Dec 2026")
    assert not is_closed(event, datetime(2026, 12, 12, 20, 0, tzinfo=IST))
    assert is_closed(event, datetime(2026, 12, 13, 0, 1, tzinfo=IST))
    later = replace(event, deadline=datetime(2026, 12, 30, tzinfo=IST))
    assert not is_closed(later, datetime(2026, 12, 13, 9, 0, tzinfo=IST))  # a readable deadline decides


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("/d/e/2PACX-1a/pubhtml?gid=5&single=true", "/d/e/2PACX-1a/pub?gid=5&single=true&output=csv"),
        ("/d/e/2PACX-1a/pubhtml", "/d/e/2PACX-1a/pub?output=csv"),
        ("/d/e/2PACX-1a/pub?gid=0&single=true&output=csv", "/d/e/2PACX-1a/pub?gid=0&single=true&output=csv"),
    ],
)
def test_published_web_page_link_becomes_csv(given, expected):
    base = "https://docs.google.com/spreadsheets"
    assert normalize_sheet_url(base + given) == base + expected


@responses.activate
def test_gateway_timeout_is_not_resent_unless_safe(session, sleep):
    responses.post("https://x.org/p", status=504)
    request_with_retry(session, "POST", "https://x.org/p", sleep=sleep)
    assert len(responses.calls) == 1
    request_with_retry(session, "POST", "https://x.org/p", sleep=sleep, idempotent=True)
    assert len(responses.calls) == 4


def test_slow_ai_gives_way_to_templates(cfg, item, clean_env, session, monkeypatch):
    clean_env.setenv("GEMINI_API_KEY", "k" * 20)
    clock = iter([0, 0, 100, 200, 300])
    monkeypatch.setattr(ai.time, "monotonic", lambda: next(clock))
    writer = ai.AIWriter(cfg, "", session, NOW)
    tried = []

    def slow(model, *args):
        tried.append(model)
        raise requests.Timeout("slow")

    monkeypatch.setattr(writer, "_call_gemini", slow)
    monkeypatch.setattr(writer, "build_prompt", lambda *a: ("", ""))
    assert writer.generate(item, {"discord": None}, {}) is None
    assert len(tried) == 2  # 0 s and 100 s; at 200 s the 180 s budget is spent


def test_health_reports_a_broken_platform(root, fake_env, session, net, sent, clean_env):
    for name in ("LINKEDIN_ACCESS_TOKEN", "IG_ACCESS_TOKEN", "TELEGRAM_CHANNEL_ID"):
        clean_env.delenv(name)
    net.get(DISCORD, status=404)
    net.post(TG.replace("sendMessage", "getChat"), json={"ok": True, "result": {"first_name": "Owner"}})
    assert cmd_health(load_config(root), session, NOW) == 0
    assert len(sent) == 1 and "Discord" in sent[0]["text"] and "webhook not found" in sent[0]["text"]


@pytest.mark.parametrize(("status", "words"), [(404, "does not exist"), (401, "asks for a login")])
def test_dead_site_link_is_reported(root, clean_env, session, net, sent, status, words):
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_CHAT_ID"):
        clean_env.setenv(name, FAKE_ENV[name])
    cfg = load_config(root)
    net.get(cfg.brand["site_url"], status=status)
    net.post(TG.replace("sendMessage", "getChat"), json={"ok": True, "result": {"first_name": "Owner"}})
    assert cmd_health(cfg, session, NOW) == 0
    assert len(sent) == 1 and words in sent[0]["text"]
    assert _check_links(cfg, session, [])[0] == "FAIL"


@pytest.mark.parametrize("status", [200, 403, 503])
def test_unclear_answers_are_not_called_dead(session, net, status):
    net.get("https://x.org/e", status=status)
    assert dead_link(session, "https://x.org/e") is None


@pytest.mark.parametrize(("name", "job"), [("post.yml", "run"), ("health.yml", "health")])
def test_workflows_read_the_newest_state(name, job):
    checkout = next(s for s in load_workflow(name)["jobs"][job]["steps"] if "checkout" in s.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ github.ref_name }}"


def test_log_keeps_months_of_posts(cfg):
    per_day = 3 * 7
    assert State(cfg.root, max_entries=cfg.get("state.max_log_entries")).max_entries / per_day > 180
