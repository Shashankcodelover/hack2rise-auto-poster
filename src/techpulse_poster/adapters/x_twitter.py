"""X / Twitter: intentionally not built.

TODO: the free X API tier is too restricted for reliable automated posting. If that changes, implement
_publish with the official v2 POST /2/tweets endpoint (OAuth 1.0a user context) and add its secrets to
.env.example. Until then this adapter always reports 'skipped'.
"""

from __future__ import annotations

from .base import Adapter


class XAdapter(Adapter):
    name = "x"
    title = "X (Twitter)"

    def flag(self) -> bool:
        return False

    def enabled(self) -> bool:
        return False

    def skip_reason(self) -> str:
        return "not built: the free X API is too restricted"
