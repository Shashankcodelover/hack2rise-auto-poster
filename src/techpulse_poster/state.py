"""Repo-file memory: posted log (idempotency) and token metadata (expiry warnings)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .config import ConfigError


class StateError(ConfigError):
    """A state file exists but cannot be read: refuse to run rather than risk double-posting."""


def utcnow() -> datetime:
    return datetime.now(UTC)


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]


class State:
    def __init__(self, root: Path, max_entries: int = 500):
        self.dir = Path(root) / "state"
        self.log_path = self.dir / "posted_log.json"
        self.meta_path = self.dir / "token_meta.json"
        self.max_entries = max_entries
        self.entries: list[dict[str, Any]] = self._read(self.log_path, [])
        self.token_meta: dict[str, Any] = self._read(self.meta_path, {})
        if not isinstance(self.entries, list) or not isinstance(self.token_meta, dict):
            raise StateError("state files have the wrong shape (posted_log must be a list, token_meta a dict)")
        self._keys = {e.get("key") for e in self.entries if isinstance(e, dict)}

    @staticmethod
    def _read(path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return default
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise StateError(f"{path.name} is not valid JSON ({exc}); fix or restore it from git") from exc

    @staticmethod
    def key(item_id: str, platform: str) -> str:
        return f"{item_id}:{platform}"

    def is_posted(self, item_id: str, platform: str) -> bool:
        return self.key(item_id, platform) in self._keys

    def record(self, item_id: str, platform: str, post_id: str | None, slot: int) -> None:
        key = self.key(item_id, platform)
        stamp = utcnow().replace(microsecond=0).isoformat().replace("+00:00", "Z")
        self.entries.append({"key": key, "post_id": post_id, "ts": stamp, "slot": slot})
        self._keys.add(key)

    # ------------------------------------------------------------ tokens

    def touch_token(self, platform: str, token: str, today: date | None = None) -> dict[str, Any]:
        """Remember when a token was first seen; a new token value resets the issue date."""
        today = today or utcnow().date()
        fp = token_fingerprint(token)
        meta = self.token_meta.get(platform)
        if not isinstance(meta, dict) or meta.get("fingerprint") != fp:
            meta = {"fingerprint": fp, "issued": today.isoformat()}
            self.token_meta[platform] = meta
        return meta

    def set_token_issued(
        self, platform: str, token: str, issued: date, expires: date | None = None
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {"fingerprint": token_fingerprint(token), "issued": issued.isoformat()}
        if expires:
            meta["expires"] = expires.isoformat()
        self.token_meta[platform] = meta
        return meta

    # ------------------------------------------------------------ persistence

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.entries = self.entries[-self.max_entries :]
        self._keys = {e.get("key") for e in self.entries if isinstance(e, dict)}
        self._write(self.log_path, self.entries)
        self._write(self.meta_path, self.token_meta)

    @staticmethod
    def _write(path: Path, data: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
