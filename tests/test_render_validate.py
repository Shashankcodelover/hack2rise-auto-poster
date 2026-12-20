import os
from pathlib import Path

import pytest
from conftest import NOW

from hack2rise_poster.render import PLATFORMS, Renderer, shorten
from hack2rise_poster.validate import parse_banned_phrases, spec_for, validate_post

GOLDEN = Path(__file__).parent / "golden"


@pytest.mark.parametrize("kind", ["plain", "event"])
@pytest.mark.parametrize("platform", PLATFORMS)
def test_every_template_renders_and_matches_golden(cfg, item, event, platform, kind):
    """plain = a news/tool item without dates; event = a hackathon row with every fact column filled."""
    subject = event if kind == "event" else item
    renderer = Renderer(cfg, NOW)
    spec = spec_for(cfg, platform)
    text = renderer.render_fitted(platform, subject, spec.limit)
    assert "{{" not in text and "{%" not in text
    assert len(text) <= spec.limit
    # templates must pass the same checks as AI text, voice and invented-facts guard included
    assert validate_post(platform, text, subject, spec, allowed_urls=[cfg.brand["site_url"]]) == []
    golden = GOLDEN / (f"{platform}.txt" if kind == "plain" else f"{platform}_event.txt")
    if os.environ.get("UPDATE_GOLDEN") == "1":
        golden.write_text(text + "\n", encoding="utf-8")
    assert text + "\n" == golden.read_text(encoding="utf-8")


def test_bluesky_fits_300_with_long_summary(cfg, item):
    from dataclasses import replace

    long_item = replace(item, summary="Very long summary sentence about the hackathon. " * 40)
    text = Renderer(cfg, NOW).render_fitted("bluesky", long_item, 300)
    assert len(text) <= 300 and item.url in text


def test_telegram_template_escapes_html(cfg, item):
    from dataclasses import replace

    nasty = replace(item, title="Tom & Jerry <script>")
    text = Renderer(cfg, NOW).render("telegram", nasty)
    assert "Tom &amp; Jerry &lt;script&gt;" in text


def test_finalize_telegram_ai_text_is_escaped_and_bold(cfg):
    out = Renderer.finalize("telegram", "Big news & more\nline <two>", "ai")
    assert out == "<b>Big news &amp; more</b>\nline &lt;two&gt;"


def test_shorten():
    assert shorten("abc", None) == "abc"
    assert shorten("abc", 0) == ""
    assert shorten("First sentence here. Second one is longer.", 30) == "First sentence here."
    assert shorten("one two three four five", 12).endswith("…")


def test_banned_phrases_parsed_from_style_guide(cfg):
    guide = (cfg.root / "memory" / "style_guide.md").read_text(encoding="utf-8")
    banned = parse_banned_phrases(guide)
    assert "game-changer" in banned and "click here" in banned
    assert not any("hashtag" in b.lower() for b in banned)


class TestValidate:
    @pytest.fixture
    def spec(self, cfg):
        return spec_for(cfg, "discord")

    def test_valid(self, item, spec):
        assert validate_post("discord", f"Hello\n{item.url}", item, spec) == []

    def test_over_length(self, item, cfg):
        spec = spec_for(cfg, "bluesky")
        problems = validate_post("bluesky", "x" * 400 + " " + item.url, item, spec)
        assert any("too long" in p for p in problems)

    def test_extra_url(self, item, spec):
        problems = validate_post("discord", f"{item.url} and https://evil.example.com/x", item, spec)
        assert any("other than the item URL" in p for p in problems)

    def test_site_url_allowed(self, item, spec):
        text = f"{item.url}\nMore: <https://final-techpullse.vercel.app>"
        assert validate_post("discord", text, item, spec, allowed_urls=["https://final-techpullse.vercel.app"]) == []

    def test_banned_phrase(self, item, spec):
        problems = validate_post("discord", f"A game-changer! {item.url}", item, spec, banned=["game-changer"])
        assert any("banned phrase" in p for p in problems)

    def test_missing_url(self, item, spec):
        assert any("missing the item URL" in p for p in validate_post("discord", "no link", item, spec))

    def test_duplicate_url(self, item, spec):
        problems = validate_post("discord", f"{item.url} {item.url}", item, spec)
        assert any("exactly once" in p for p in problems)

    def test_placeholder(self, item, spec):
        assert any("placeholder" in p for p in validate_post("discord", f"{{{{ x }}}} {item.url}", item, spec))

    def test_hashtags_limited(self, item, spec):
        assert any("hashtags" in p for p in validate_post("discord", f"#AI {item.url}", item, spec))
        assert validate_post("discord", f"Today's #1 pick {item.url}", item, spec) == []

    def test_template_mode_ignores_voice_rules(self, item, spec):
        text = f"guaranteed #AI {item.url}"
        assert validate_post("discord", text, item, spec, banned=["guaranteed"], check_voice=False) == []

    def test_instagram_needs_no_url(self, item, cfg):
        assert validate_post("instagram", "Link in bio", item, spec_for(cfg, "instagram")) == []
