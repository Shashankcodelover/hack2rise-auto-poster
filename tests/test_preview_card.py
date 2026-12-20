"""The vibrant card theme and the preview page."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
import responses
from conftest import IST, NOW, REPO
from PIL import Image, ImageDraw

from hack2rise_poster import card
from hack2rise_poster.__main__ import main
from hack2rise_poster.card import _card_colors, _draw_mixed, _font, _has_glyph, make_card
from hack2rise_poster.preview import build_preview


def _count(image: Image.Image, test) -> int:
    raw = image.convert("RGB").tobytes()
    return sum(1 for px in zip(raw[0::3], raw[1::3], raw[2::3], strict=True) if test(*px))


def _saffron(r, g, b):
    return r > 235 and 100 < g < 145 and b < 60


def _pink(r, g, b):
    return r > 235 and g < 90 and 100 < b < 150


# ---------------------------------------------------------------- vibrant card


def test_vibrant_is_the_default_theme(cfg, event, tmp_path):
    assert cfg.get("card.theme") == "vibrant"
    with Image.open(make_card(event, cfg, tmp_path, now=NOW)) as image:
        assert image.size == (1080, 1080) and image.format == "JPEG"
        assert _count(image, _saffron) > 3000  # the deadline badge


def test_urgent_event_gets_the_pink_closing_soon_badge(cfg, event, tmp_path):
    soon = replace(event, deadline=datetime(2026, 12, 13, 18, 0, tzinfo=IST))
    with Image.open(make_card(soon, cfg, tmp_path, now=NOW)) as image:
        assert _count(image, _pink) > 3000


@pytest.mark.parametrize("theme", ["ticket", "vibrant", "nonsense", ""])
def test_every_theme_value_renders(cfg, event, item, tmp_path, theme):
    cfg.data.setdefault("card", {})["theme"] = theme
    for it in (event, item):
        with Image.open(make_card(it, cfg, tmp_path, now=NOW)) as image:
            assert image.size == (1080, 1080)


def test_card_colours_ignore_bad_values(cfg):
    cfg.data["card"] = {"colors": {"bg": "#000000", "accent": "orange", "pop": "#GGGGGG", "nope": "#123456"}}
    colors = _card_colors(cfg)
    assert colors["bg"] == "#000000"
    assert colors["accent"] == "#FF7A1A" and colors["pop"] == "#FF3D7F"
    assert "nope" not in colors


def test_rupee_sign_is_drawn_from_the_fallback_font():
    heavy = _font("heavy", 60)
    assert not _has_glyph(heavy, "₹") and _has_glyph(heavy, "A") and _has_glyph(heavy, " ")
    assert _has_glyph(_font("sans_bold", 60), "₹")
    boxed, mixed = (Image.new("L", (200, 100), 0) for _ in range(2))
    ImageDraw.Draw(boxed).text((10, 10), "₹5", font=heavy, fill=255)
    _draw_mixed(ImageDraw.Draw(mixed), (10, 10), "₹5", heavy, 255)
    assert boxed.tobytes() != mixed.tobytes()


def test_vibrant_card_handles_long_values_and_no_facts(cfg, event, item, tmp_path):
    long_prize = replace(event, prize="₹10,00,000 in cash prizes, internships at partner companies and swag kits",
                         title="A " * 80)
    plain = replace(item, summary="", title="🚀🔥")
    for it in (long_prize, plain):
        with Image.open(make_card(it, cfg, tmp_path, now=NOW)) as image:
            assert image.size == (1080, 1080)


def test_vibrant_card_without_bundled_fonts_still_renders(cfg, event, tmp_path, monkeypatch):
    monkeypatch.setattr(card, "FONT_DIR", tmp_path / "missing")
    monkeypatch.setattr(card, "_GLYPHS", {})
    with Image.open(card.make_card(event, cfg, tmp_path, now=NOW)) as image:
        assert image.size == (1080, 1080)


# ---------------------------------------------------------------- preview


SHEET = REPO / "fixtures" / "sample_sheet.csv"


def test_preview_shows_every_slot_and_platform_without_network(cfg, tmp_path):
    out = tmp_path / "pv"
    with responses.RequestsMock() as rsps:  # any HTTP call would raise: the preview must work offline
        page = build_preview(cfg, out, source_file=str(SHEET), now=NOW)
        assert not rsps.calls
    text = page.read_text(encoding="utf-8")
    for slot in (1, 2, 3):
        assert f"Slot {slot} · " in text
    for platform in ("discord", "telegram", "linkedin", "instagram", "bluesky", "mastodon", "whatsapp"):
        assert f"<h3>{platform}<span" in text
    assert "Smart India Hackathon" in text
    assert "Skipped: registration closed" in text and "Festive Hacks" in text
    assert "nothing was posted" in text
    assert "&lt;b&gt;" not in text  # Telegram is shown as a reader sees it, not as raw HTML
    cards = list((out / "cards").glob("*.jpg"))
    assert len(cards) == 3
    assert all(f"cards/{c.name}" in text for c in cards)


def test_preview_escapes_sheet_text(cfg, item, tmp_path):
    from hack2rise_poster.models import Post
    from hack2rise_poster.preview import SlotPreview, render_page

    evil = replace(item, title='<script>alert(1)</script> R&D "Cup"', url='https://example.org/"><svg onload=x>')
    post = Post(platform="discord", text="<img src=x onerror=alert(1)>", source_item_id=evil.id, origin="template")
    text = render_page(cfg, [SlotPreview(1, evil, {"discord": post}), SlotPreview(2, None)], [], [], NOW, False)
    assert "<script>" not in text and "<img src=x" not in text and "<svg" not in text
    assert "&lt;script&gt;" in text and "R&amp;D &quot;Cup&quot;" in text
    assert "No open item for this slot" in text


def test_preview_with_one_open_item_leaves_other_slots_empty(cfg, tmp_path):
    sheet = tmp_path / "one.csv"
    sheet.write_text("rank,title,url,Last Date\n1,Only hack,https://example.org/x,31/12/2026\n", encoding="utf-8")
    text = build_preview(cfg, tmp_path / "pv", source_file=str(sheet), now=NOW).read_text(encoding="utf-8")
    assert "Only hack" in text and text.count("No open item for this slot") == 2


def test_preview_marks_platforms_already_posted(cfg, tmp_path):
    from hack2rise_poster.sources import fetch_items
    from hack2rise_poster.state import State

    first = fetch_items(cfg, source_file=str(SHEET))[0]
    state = State(cfg.root)
    state.record(first.id, "discord", "1", 1)
    state.save()
    text = build_preview(cfg, tmp_path / "pv", source_file=str(SHEET), now=NOW).read_text(encoding="utf-8")
    assert "Already posted on discord" in text


def test_preview_with_ai_but_no_key_uses_templates(cfg, tmp_path):
    with responses.RequestsMock():
        text = build_preview(cfg, tmp_path / "pv", source_file=str(SHEET), use_ai=True, now=NOW).read_text(
            encoding="utf-8")
    assert "template · " in text and "ai:" not in text


def test_preview_cli(root, tmp_path, capsys):
    out = tmp_path / "cli-preview"
    assert main(["preview", "--source-file", str(SHEET), "--out", str(out)]) == 0
    assert (out / "index.html").is_file()
    assert "Nothing was posted" in capsys.readouterr().out


def test_preview_cli_reports_a_broken_source(root, tmp_path):
    assert main(["preview", "--source-file", str(tmp_path / "missing.csv"), "--out", str(tmp_path / "x")]) == 1
