from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests
import yaml

from techpulse_poster.config import ENV_NAMES, load_config
from techpulse_poster.models import Item, item_id_for

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "fixtures"
API = FIXTURES / "api"
NOW = datetime(2026, 12, 12, 3, 30, tzinfo=UTC)

FAKE_ENV = {
    "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/123456/discordSECRETtoken",
    "TELEGRAM_BOT_TOKEN": "123456789:AAtelegramSECRETtokenvalue1234567890",
    "TELEGRAM_CHANNEL_ID": "@techpulse_test",
    "TELEGRAM_OWNER_CHAT_ID": "987654321",
    "LINKEDIN_ACCESS_TOKEN": "linkedinSECRETtoken123",
    "LINKEDIN_PERSON_URN": "urn:li:person:AbC123xYz",
    "IG_USER_ID": "17841400000000000",
    "IG_ACCESS_TOKEN": "igSECRETtoken123456",
    "BLUESKY_HANDLE": "techpulse.bsky.social",
    "BLUESKY_APP_PASSWORD": "abcd-efgh-ijkl-mnop",
    "MASTODON_INSTANCE": "mastodon.social",
    "MASTODON_ACCESS_TOKEN": "mastodonSECRETtoken123",
}


def api(name: str) -> dict:
    return json.loads((API / name).read_text(encoding="utf-8"))


def deep_merge(base: dict, override: dict) -> dict:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def write_config(root: Path, overrides: dict) -> None:
    path = root / "config.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    path.write_text(yaml.safe_dump(deep_merge(data, overrides)), encoding="utf-8")


ALL_ON = {"platforms": {p: {"enabled": True} for p in ("linkedin", "instagram", "bluesky", "mastodon")}}


@pytest.fixture
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name in ENV_NAMES or name.startswith("GITHUB_") or name == "TECHPULSE_ROOT":
            monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def root(tmp_path, clean_env):
    for folder in ("memory", "fixtures"):
        shutil.copytree(REPO / folder, tmp_path / folder)
    shutil.copy(REPO / "config.yaml", tmp_path / "config.yaml")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "posted_log.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "state" / "token_meta.json").write_text("{}\n", encoding="utf-8")
    clean_env.setenv("TECHPULSE_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def cfg(root):
    return load_config(root)


@pytest.fixture
def fake_env(clean_env):
    for key, value in FAKE_ENV.items():
        clean_env.setenv(key, value)
    return FAKE_ENV


@pytest.fixture
def item() -> Item:
    url = "https://final-techpullse.vercel.app/hackathons/sih-2026"
    return Item(
        id=item_id_for(url),
        rank=1,
        title="Smart India Hackathon 2026: internal round registrations open",
        url=url,
        summary="Teams of 6 can register for the college-level round. Winners get ₹1,00,000 per problem.",
    )


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def sleep(sleeps):
    return sleeps.append


@pytest.fixture
def session() -> requests.Session:
    return requests.Session()
