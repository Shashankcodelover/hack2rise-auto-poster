import json

import pytest
from conftest import FIXTURES

from techpulse_poster.select import select_item
from techpulse_poster.sources import parse_rss
from techpulse_poster.state import State, StateError

PLATFORMS = ["discord", "telegram"]


@pytest.fixture
def items():
    return parse_rss((FIXTURES / "sample_feed.xml").read_bytes(), limit=10)


def test_slot_k_posts_rank_k(items, root):
    state = State(root)
    for slot in (1, 2, 3):
        assert select_item(items, slot, PLATFORMS, state).rank == slot


def test_partially_posted_item_is_selected_again(items, root):
    state = State(root)
    state.record(items[0].id, "discord", "1", 1)
    assert select_item(items, 1, PLATFORMS, state) is items[0]


def test_fully_posted_falls_back_beyond_rank_3(items, root):
    state = State(root)
    for platform in PLATFORMS:
        state.record(items[0].id, platform, "1", 1)
    assert select_item(items, 1, PLATFORMS, state).rank == 4
    for platform in PLATFORMS:
        state.record(items[3].id, platform, "2", 1)
    assert select_item(items, 1, PLATFORMS, state).rank == 5


def test_nothing_to_post(items, root):
    state = State(root)
    for item in items:
        for platform in PLATFORMS:
            state.record(item.id, platform, "x", 1)
    assert select_item(items, 2, PLATFORMS, state) is None


def test_invalid_slot(items, root):
    with pytest.raises(ValueError):
        select_item(items, 4, PLATFORMS, State(root))


def test_state_round_trip_and_trim(root):
    state = State(root, max_entries=500)
    for n in range(520):
        state.record(f"item{n}", "discord", str(n), 1)
    state.save()
    saved = json.loads((root / "state" / "posted_log.json").read_text(encoding="utf-8"))
    assert len(saved) == 500
    assert saved[0]["key"] == "item20:discord" and saved[-1]["key"] == "item519:discord"
    assert set(saved[0]) == {"key", "post_id", "ts", "slot"} and saved[0]["ts"].endswith("Z")
    reloaded = State(root)
    assert reloaded.is_posted("item519", "discord")
    assert not reloaded.is_posted("item0", "discord")


def test_corrupt_state_refuses_to_run(root):
    (root / "state" / "posted_log.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(StateError):
        State(root)


def test_token_fingerprint_resets_issue_date(root):
    from datetime import date

    state = State(root)
    first = state.touch_token("linkedin", "token-one", date(2026, 10, 1))
    again = state.touch_token("linkedin", "token-one", date(2026, 11, 1))
    assert again["issued"] == first["issued"] == "2026-10-01"
    rotated = state.touch_token("linkedin", "token-two", date(2026, 12, 1))
    assert rotated["issued"] == "2026-12-01"
    assert "token-one" not in json.dumps(state.token_meta)
