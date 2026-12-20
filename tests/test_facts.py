"""Event facts: reading the sheet's date/mode/team/prize columns, wording them, skipping closed events."""

import logging
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest
import responses
from conftest import FIXTURES, IST, NOW

from hack2rise_poster.config import load_config
from hack2rise_poster.facts import (
    build_facts,
    clip,
    countdown,
    normalize_mode,
    normalize_team,
    open_items,
    parse_when,
)
from hack2rise_poster.render import Renderer
from hack2rise_poster.runner import run
from hack2rise_poster.sources import parse_sheet_csv
from hack2rise_poster.validate import invented_facts, spec_for, validate_post


def at(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=IST)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-20", at(2026, 12, 20, 23, 59)),  # date only = end of that day for a deadline
        ("2026-12-20 18:00", at(2026, 12, 20, 18)),
        ("2026-12-20T18:00:00+00:00", datetime(2026, 12, 20, 18, tzinfo=UTC)),
        ("20/12/2026", at(2026, 12, 20, 23, 59)),
        ("12/20/2026", at(2026, 12, 20, 23, 59)),  # 20 cannot be a month
        ("05/12/2026", at(2026, 12, 5, 23, 59)),  # day first (India) by default
        ("20-12-2026 6:30 PM", at(2026, 12, 20, 18, 30)),
        ("20 Dec 2026", at(2026, 12, 20, 23, 59)),
        ("Dec 20, 2026", at(2026, 12, 20, 23, 59)),
        ("Sunday, 20th December 2026, 11:59 pm IST", at(2026, 12, 20, 23, 59)),
        ("20.12.26", at(2026, 12, 20, 23, 59)),
        ("Jan 5 2027 at 9am", at(2027, 1, 5, 9)),
        ("12 am, 1 Jan 2027", at(2027, 1, 1, 0)),  # time first
        ("11:59 PM on 20 Dec 2026", at(2026, 12, 20, 23, 59)),
        ("Dec 20 26", None),  # 26 could be a day or a year
        ("9-10 Jan 2027", None),  # a range is shown as written, not cut to one day
        ("1 or 2 Jan 2027", None),  # two candidate days: never guess
        ("2026 Dec 20 2027", None),
        ("20 Dec", None),  # no year: too risky to place in time
        ("soon", None),
        ("31/02/2026", None),
        ("", None),
    ],
)
def test_parse_when(text, expected):
    assert parse_when(text, IST, end_of_day=True) == expected


def test_parse_when_month_first_option_and_start_of_day():
    assert parse_when("05/12/2026", IST, day_first=False) == at(2026, 5, 12)
    assert parse_when("2026-12-20", IST) == at(2026, 12, 20)


@pytest.mark.parametrize(
    ("raw", "mode"),
    [("online", "Online"), ("Virtual", "Online"), ("In-person", "Offline"), ("On-site", "Offline"),
     ("Online + Offline finale", "Hybrid"), ("hybrid", "Hybrid"), ("", ""), ("Campus round", "Campus round")],
)
def test_normalize_mode(raw, mode):
    assert normalize_mode(raw) == mode


@pytest.mark.parametrize(
    ("raw", "team"),
    [("1 - 4 members", "1–4 members"), ("2 to 4", "2–4 members"), ("4", "up to 4 members"), ("1", "Solo"),
     ("3-3", "3 members"), ("Solo or duo", "Solo or duo"), ("", "")],
)
def test_normalize_team(raw, team):
    assert normalize_team(raw) == team


def test_clip_keeps_words_and_removes_pipes():
    assert clip("a | b") == "a · b"
    out = clip("word " * 40, 30)
    assert len(out) <= 30 and out.endswith("…")


@pytest.mark.parametrize(
    ("deadline", "now", "text"),
    [
        (at(2026, 12, 20, 23, 59), at(2026, 12, 12, 9), "closes in 8 days"),
        (at(2026, 12, 13, 18), at(2026, 12, 12, 9), "closes tomorrow"),
        (at(2026, 12, 12, 18), at(2026, 12, 12, 9), "closes today"),
        (at(2026, 12, 12, 9, 30), at(2026, 12, 12, 9), "closes in under an hour"),
        (at(2026, 12, 13, 0, 30), at(2026, 12, 12, 23), "closes tomorrow"),  # calendar days, not 24 h
    ],
)
def test_countdown(deadline, now, text):
    assert countdown(deadline, now) == text


def test_build_facts_full(event):
    facts = build_facts(event, NOW, IST)
    assert facts.deadline == "Sun, 20 Dec, 11:59 PM IST (closes in 8 days)"
    assert facts.deadline_short == "Closes Sun, 20 Dec"
    assert not facts.urgent
    assert facts.when == "Sat, 9 Jan 2027"  # another year: the year is shown
    assert facts.where == "Offline · Bengaluru"
    assert facts.team == "up to 6 members"
    assert [emoji for emoji, _ in facts.lines] == ["⏳", "📅", "🏆", "📍", "👥", "🏢"]
    assert facts.compact() == "Closes Sun, 20 Dec · Prize: ₹1,00,000 per problem statement · Offline · Bengaluru"


def test_build_facts_urgent_and_empty(item, event):
    soon = replace(event, deadline=at(2026, 12, 13, 18))
    facts = build_facts(soon, NOW, IST)
    assert facts.urgent and facts.deadline_short == "Closes tomorrow"
    assert "6:00 PM IST" in facts.deadline
    plain = build_facts(item, NOW, IST)
    assert not plain.any and plain.compact() == "" and not plain.urgent


def test_build_facts_text_only_values_and_ranges(item):
    odd = replace(item, deadline_text="first week of Jan", event_date=at(2027, 1, 9), event_text="9-10 Jan 2027",
                  mode="online", location="Online")
    facts = build_facts(odd, NOW, IST)
    assert facts.deadline == "first week of Jan" and facts.deadline_short == "Closes first week of Jan"
    assert facts.when == "9-10 Jan 2027"  # a range is shown as written, never cut to its first day
    assert facts.where == "Online"  # "Online · Online" would be silly


def test_open_items_skips_closed_and_renumbers(item):
    closed = replace(item, id="a", rank=1, deadline=NOW - timedelta(minutes=1))
    unknown = replace(item, id="b", rank=2, deadline=None, deadline_text="soon")
    later = replace(item, id="c", rank=3, deadline=NOW + timedelta(days=1))
    still_open, gone = open_items([closed, unknown, later], NOW)
    assert [(i.id, i.rank) for i in still_open] == [("b", 1), ("c", 2)]
    assert [i.id for i in gone] == ["a"]


def test_sheet_fact_columns_and_header_aliases():
    items = parse_sheet_csv((FIXTURES / "sample_sheet.csv").read_text(encoding="utf-8"), limit=10, tz=IST)
    sih, gcp, sprint, festive, cie = items
    assert sih.deadline == at(2026, 12, 20, 23, 59)  # "Last Date" 20/12/2026
    assert sih.event_text == "9-10 Jan 2027" and sih.event_date is None
    assert (sih.mode, sih.location, sih.team_size) == ("Offline", "Bengaluru", "6")
    assert sih.organizer == "Ministry of Education"
    assert sih.prize == "₹1,00,000 per problem statement" and sih.hashtags == ["SIH2026"]
    assert gcp.deadline is None and gcp.prize == ""
    assert sprint.deadline == at(2026, 12, 31, 23, 59)
    assert festive.deadline == at(2026, 12, 5, 23, 59) and normalize_mode(festive.mode) == "Offline"
    assert cie.title.startswith("CIE clash checker")


def test_unreadable_deadline_is_kept_as_text_and_never_skips(caplog):
    caplog.set_level(logging.WARNING)
    csv_text = "rank,title,url,deadline\n1,Hack,https://x.org/1,around Christmas\n"
    (only,) = parse_sheet_csv(csv_text, tz=IST)
    assert only.deadline is None and only.deadline_text == "around Christmas"
    assert "never used to skip" in caplog.text
    assert open_items([only], NOW)[0] == [only]


def test_run_skips_closed_event_and_posts_the_next(root, session, sleep, caplog):
    sheet = root / "events.csv"
    sheet.write_text(
        "rank,title,url,summary,deadline\n"
        "1,Closed hack,https://x.org/closed,gone,2026-12-01\n"
        "2,Open hack,https://x.org/open,still open,2026-12-30\n",
        encoding="utf-8",
    )
    caplog.set_level(logging.INFO)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        code = run(load_config(root), slot=1, dry_run=True, source_file=str(sheet), session=session,
                   sleep=sleep, now=NOW)
        assert len(rsps.calls) == 0
    assert code == 0
    assert "skipped (registration closed" in caplog.text and "Closed hack" in caplog.text
    assert "https://x.org/open" in caplog.text and "https://x.org/closed\n" not in caplog.text


def test_run_with_every_event_closed_posts_nothing(root, session, sleep, caplog):
    sheet = root / "closed.csv"
    sheet.write_text("rank,title,url,deadline\n1,Old,https://x.org/old,01/12/2026\n", encoding="utf-8")
    caplog.set_level(logging.INFO)
    assert run(load_config(root), slot=1, dry_run=True, source_file=str(sheet), session=session,
               sleep=sleep, now=NOW) == 0
    assert "registration deadline in the past" in caplog.text


# ---------------------------------------------------------------- rendering with facts


def test_fit_plan_keeps_facts_before_summary(cfg, event):
    """Telegram photo captions (1024) and Bluesky (300) give up the summary before the facts."""
    long = replace(event, summary="A long paragraph about the hackathon and its themes. " * 30)
    renderer = Renderer(cfg, NOW)
    caption = renderer.render_fitted("telegram", long, 1024)
    assert len(caption) <= 1024 and "Registration closes" in caption and "Prizes:" in caption
    sky = renderer.render_fitted("bluesky", long, 300)
    assert len(sky) <= 300 and "Closes Sun, 20 Dec" in sky and event.url in sky


def test_fit_plan_last_resort_still_has_title_and_link(cfg, event):
    huge = replace(event, title="Very long title " * 30, prize="₹" + "9" * 80, location="L" * 50)
    text = Renderer(cfg, NOW).render_fitted("bluesky", huge, 300)
    assert len(text) <= 300 and event.url in text and text.startswith("Very long title")


def test_event_vs_plain_wording(cfg, item, event):
    renderer = Renderer(cfg, NOW)
    ev = renderer.render("discord", event)
    assert "👉 Register:" in ev and cfg.brand["cta"] in ev
    plain = renderer.render("discord", item)
    assert "👉 Details:" in plain and cfg.brand["tagline"] in plain and "Register" not in plain
    urgent = renderer.render("discord", replace(event, deadline=at(2026, 12, 13, 18)))
    assert urgent.startswith("⏰ **Closing soon**")
    assert "Who would you build this with?" in renderer.render("linkedin", event)
    insta = renderer.render("instagram", event)
    assert "link in bio" in insta and "http" not in insta


def test_site_url_override_reaches_every_post(root, clean_env, event):
    clean_env.setenv("SITE_URL", "https://hack2rise.example.org")
    cfg = load_config(root)
    text = Renderer(cfg, NOW).render("telegram", event)
    assert "https://hack2rise.example.org" in text and "vercel" not in text.replace(event.url, "")


# ---------------------------------------------------------------- invented-facts guard (AI text only)


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("Win ₹1,00,000! Registration closes 20 Dec.", True),
        ("Win ₹1 lakh, closes Dec 20th", True),  # same amount, other wording
        ("Prize pool Rs. 100000", True),
        ("Teams of 6, Sun, 20 Dec, 11:59 PM", True),
        ("Event on 9 Jan", True),
        ("Win ₹5,00,000", False),
        ("Get $300 in credits", False),
        ("10 lakh prize", False),
        ("Closes 21 Dec", False),
    ],
)
def test_invented_facts(event, text, ok):
    assert (invented_facts(text, event) == []) is ok


def test_invented_amount_rejects_ai_post_but_not_template(cfg, event):
    spec = spec_for(cfg, "discord")
    bad = f"Win ₹10,00,000!\n{event.url}"
    assert any("amount" in p for p in validate_post("discord", bad, event, spec))
    assert validate_post("discord", bad, event, spec, check_voice=False) == []


def test_deadline_time_zone_is_the_owners(event):
    from zoneinfo import ZoneInfo

    utc_deadline = replace(event, deadline=datetime.combine(datetime(2026, 12, 20).date(), time(18, 29), tzinfo=UTC))
    facts = build_facts(utc_deadline, NOW, ZoneInfo("Asia/Kolkata"))
    assert facts.deadline.startswith("Sun, 20 Dec, 11:59 PM IST")
