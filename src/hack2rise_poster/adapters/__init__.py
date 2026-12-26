"""Platform adapters, in publishing order. The WhatsApp relay always goes last."""

from .base import Adapter, PublishError
from .bluesky import BlueskyAdapter
from .discord import DiscordAdapter
from .instagram import InstagramAdapter
from .instagram_reels import InstagramReelsAdapter
from .linkedin import LinkedInAdapter
from .mastodon import MastodonAdapter
from .telegram import TelegramAdapter, TelegramClient
from .whatsapp_relay import WhatsAppRelayAdapter
from .x_twitter import XAdapter
from .youtube import YouTubeAdapter

ADAPTER_CLASSES: tuple[type[Adapter], ...] = (
    DiscordAdapter,
    TelegramAdapter,
    LinkedInAdapter,
    InstagramAdapter,
    BlueskyAdapter,
    MastodonAdapter,
    YouTubeAdapter,
    InstagramReelsAdapter,
    XAdapter,
    WhatsAppRelayAdapter,
)

__all__ = [
    "ADAPTER_CLASSES",
    "Adapter",
    "BlueskyAdapter",
    "DiscordAdapter",
    "InstagramAdapter",
    "InstagramReelsAdapter",
    "LinkedInAdapter",
    "MastodonAdapter",
    "PublishError",
    "TelegramAdapter",
    "TelegramClient",
    "WhatsAppRelayAdapter",
    "XAdapter",
    "YouTubeAdapter",
]
