"""Slot selection: slot k posts ranked item k; already-posted items fall back to ranks 4..10."""

from __future__ import annotations

from collections.abc import Sequence

from .models import Item
from .state import State


def fully_posted(item: Item, platforms: Sequence[str], state: State) -> bool:
    return bool(platforms) and all(state.is_posted(item.id, p) for p in platforms)


def select_item(
    items: Sequence[Item],
    slot: int,
    platforms: Sequence[str],
    state: State,
    top_n: int = 3,
    max_rank: int = 10,
) -> Item | None:
    """Return the item to post for this slot, or None when everything is already posted.

    An item only partly posted (for example one platform failed earlier) is selected again;
    the per-platform log then skips the platforms that already have it.
    """
    if not 1 <= slot <= top_n:
        raise ValueError(f"slot must be between 1 and {top_n}")
    ordered = list(items)[:max_rank]
    if len(ordered) >= slot and not fully_posted(ordered[slot - 1], platforms, state):
        return ordered[slot - 1]
    for item in ordered[top_n:]:
        if not fully_posted(item, platforms, state):
            return item
    return None
