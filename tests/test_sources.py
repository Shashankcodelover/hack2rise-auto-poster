import pytest
import responses
from conftest import FIXTURES

from techpulse_poster.config import ConfigError
from techpulse_poster.models import item_id_for
from techpulse_poster.sources import SourceError, fetch_items, parse_rss, parse_sheet_csv, resolve_source


def test_rss_fixture_gives_ranked_items_with_images():
    items = parse_rss((FIXTURES / "sample_feed.xml").read_bytes(), limit=3)
    assert [i.rank for i in items] == [1, 2, 3]
    first, second, third = items
    assert first.title.startswith("Smart India Hackathon 2026")
    assert first.id == item_id_for(first.url)
    assert "<b>" not in first.summary and "Teams of 6" in first.summary and "₹1,00,000" in first.summary
    assert first.image_url == "https://images.example.org/sih-2026.jpg"  # media:content
    assert second.image_url == "https://images.example.org/gcp.png"  # enclosure
    assert third.image_url == "https://images.example.org/oss.jpg"  # <img> in description
    assert first.published is not None and first.published.tzinfo is not None


def test_rss_sorted_newest_first():
    feed = """<rss version="2.0"><channel><title>t</title>
      <item><title>Old</title><link>https://x.org/old</link><pubDate>Mon, 01 Dec 2026 00:00:00 GMT</pubDate></item>
      <item><title>New</title><link>https://x.org/new</link><pubDate>Fri, 11 Dec 2026 00:00:00 GMT</pubDate></item>
    </channel></rss>"""
    assert [i.title for i in parse_rss(feed)] == ["New", "Old"]


def test_rss_skips_unsafe_links():
    feed = """<rss version="2.0"><channel><title>t</title>
      <item><title>Bad</title><link>javascript:alert(1)</link></item>
      <item><title>Good</title><link>https://x.org/good</link></item>
    </channel></rss>"""
    assert [i.title for i in parse_rss(feed)] == ["Good"]


def test_rss_malformed_raises_clear_error():
    with pytest.raises(SourceError, match="feed"):
        parse_rss(b"this is not xml at all <<<")


def test_sheet_csv_sorted_top_3_and_bad_rows_skipped():
    items = parse_sheet_csv((FIXTURES / "sample_sheet.csv").read_text(encoding="utf-8"), limit=3)
    assert [i.rank for i in items] == [1, 2, 3]
    assert items[0].title.startswith("Smart India Hackathon")
    assert items[1].title.startswith("Google Cloud")
    assert items[2].title.startswith("Hacktoberfest")
    assert items[0].image_url == "https://images.example.org/sih-2026.jpg"
    assert items[1].image_url is None


def test_sheet_csv_all_rows_excludes_broken_rank():
    items = parse_sheet_csv((FIXTURES / "sample_sheet.csv").read_text(encoding="utf-8"), limit=10)
    assert len(items) == 5
    assert all("broken" not in i.url for i in items)


def test_sheet_csv_missing_columns_clear_error():
    with pytest.raises(SourceError, match="missing column"):
        parse_sheet_csv((FIXTURES / "malformed_sheet.csv").read_text(encoding="utf-8"))


def test_sheet_csv_html_page_clear_error():
    with pytest.raises(SourceError, match="Publish to web"):
        parse_sheet_csv("<!DOCTYPE html><html><body>Sign in</body></html>")


def test_resolve_source_prefers_sheet(cfg, clean_env):
    clean_env.setenv("SHEET_CSV_URL", "https://docs.google.com/x/pub?output=csv")
    clean_env.setenv("SOURCE_URL", "https://example.org/feed.xml")
    assert resolve_source(cfg) == ("sheet_csv", "https://docs.google.com/x/pub?output=csv")


def test_resolve_source_requires_config_when_live(cfg):
    with pytest.raises(ConfigError, match="no source configured"):
        resolve_source(cfg, dry_run=False)
    assert resolve_source(cfg, dry_run=True)[1].endswith("sample_feed.xml")


@responses.activate
def test_fetch_sheet_over_http(cfg, clean_env):
    url = "https://docs.google.com/spreadsheets/d/e/abc/pub?output=csv"
    clean_env.setenv("SHEET_CSV_URL", url)
    responses.get(url, body=(FIXTURES / "sample_sheet.csv").read_text(encoding="utf-8"))
    items = fetch_items(cfg)
    assert items[0].title.startswith("Smart India")


@responses.activate
def test_fetch_http_error_is_source_error(cfg, clean_env):
    clean_env.setenv("SOURCE_URL", "https://example.org/feed.xml")
    responses.get("https://example.org/feed.xml", status=404)
    with pytest.raises(SourceError, match="HTTP 404"):
        fetch_items(cfg)
