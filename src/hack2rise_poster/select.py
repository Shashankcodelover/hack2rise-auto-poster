"""Slot selection: slot k posts ranked item k; already-posted items fall back to ranks 4..10, then to
earlier slots' items that were missed."""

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

    An item only partly posted (for example one platform failed earlier) is selected again. The runner
    therefore asks once per platform (see select_per_platform), so a broken platform never holds up the rest.
    Items of later slots are never taken: they have their own run.
    """
    if not 1 <= slot <= top_n:
        raise ValueError(f"slot must be between 1 and {top_n}")
    ordered = list(items)[:max_rank]
    if len(ordered) >= slot and not fully_posted(ordered[slot - 1], platforms, state):
        return ordered[slot - 1]
    for item in [*ordered[top_n:], *ordered[: slot - 1]]:
        if not fully_posted(item, platforms, state):
            return item
    return None


def select_per_platform(
    items: Sequence[Item],
    slot: int,
    platforms: Sequence[str],
    state: State,
    top_n: int = 3,
    max_rank: int = 10,
) -> dict[str, Item | None]:
    """Each platform's own next item. Normally all the same; they differ only after a failure or when a
    platform was switched on later."""
    return {p: select_item(items, slot, [p], state, top_n, max_rank) for p in platforms}
