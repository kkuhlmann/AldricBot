"""Per-guildmate conversation persistence for the local LLM backend.

Each conversation is stored as JSON under
~/.aldricbot/characters/{character}/conversations/{key}.json.

The persona system message is NOT stored — it is injected at request time. That
keeps files compact and decouples persona edits from conversation state.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path


# ── File I/O helpers ──────────────────────────────────────────────────


def _path_for(conversations_dir: Path, key: str) -> Path:
    return conversations_dir / f"{key}.json"


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── ConversationStore ─────────────────────────────────────────────────


class ConversationStore:
    """Loads, prunes, and persists per-conversation message arrays.

    Stores under {character_dir}/conversations/{key}.json. Handles TTL
    expiry (rename to .expired-{ts}) and corruption (rename to .corrupt-{ts}).
    """

    SCHEMA_VERSION = 1

    def __init__(
        self,
        *,
        character_dir: Path,
        ttl_hours: int = 24,
        max_history_pairs: int = 20,
        ctx_size: int = 8192,
    ):
        self._dir = character_dir / "conversations"
        self._ttl_seconds = ttl_hours * 3600
        self._max_history_pairs = max_history_pairs
        self._ctx_size = ctx_size

    def load(self, key: str) -> list[dict]:
        """Return the persisted messages for a conversation key.

        Returns [] if no file, the file is expired, or the file is corrupt.
        Expired/corrupt files are renamed for inspection rather than deleted.
        """
        path = _path_for(self._dir, key)
        if not path.exists():
            return []

        try:
            with path.open() as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            self._rename_for_recovery(path, "corrupt")
            return []

        last_used = float(data.get("last_used_ts", 0.0))
        if last_used and (time.time() - last_used) > self._ttl_seconds:
            self._rename_for_recovery(path, "expired")
            return []

        messages = data.get("messages", [])
        if not isinstance(messages, list):
            self._rename_for_recovery(path, "corrupt")
            return []
        return messages

    def save(self, key: str, messages: list[dict]) -> None:
        """Persist a messages array for a key. Caller is responsible for pruning."""
        now = time.time()
        path = _path_for(self._dir, key)
        existing_created = None
        if path.exists():
            try:
                with path.open() as f:
                    existing_created = json.load(f).get("created_ts")
            except (json.JSONDecodeError, OSError):
                existing_created = None

        data = {
            "version": self.SCHEMA_VERSION,
            "key": key,
            "created": datetime.fromtimestamp(existing_created or now).isoformat(timespec="seconds"),
            "created_ts": existing_created or now,
            "last_used": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
            "last_used_ts": now,
            "messages": messages,
        }
        _atomic_write(path, data)

    def delete(self, key: str) -> bool:
        """Remove a conversation file. Returns True if a file was deleted."""
        path = _path_for(self._dir, key)
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False

    def _rename_for_recovery(self, path: Path, reason: str) -> None:
        """Rename a problem file with a {reason}-{ts} suffix."""
        try:
            ts = int(time.time())
            path.rename(path.with_suffix(f".json.{reason}-{ts}"))
        except OSError:
            pass


# ── Pruning ───────────────────────────────────────────────────────────


def _estimate_tokens(content: str | None) -> int:
    """Rough token estimate: 3.5 chars per token. Good enough for budget decisions."""
    if not content:
        return 0
    return max(1, len(content) // 3)


def prune_messages(
    messages: list[dict],
    *,
    max_pairs: int,
    ctx_size: int,
    reserved_tokens: int = 1500,
) -> list[dict]:
    """Trim a messages array to fit pair-count cap and token budget.

    - Keeps the most recent `max_pairs` user/assistant exchanges plus their
      associated tool messages.
    - Then drops oldest pairs until the estimated token count fits within
      `ctx_size - reserved_tokens`.
    - Tool messages are kept iff their preceding assistant message is kept.
    """
    if not messages:
        return []

    # Group messages into "pairs": each user message starts a new pair; the pair
    # includes any assistant + tool messages that follow until the next user.
    pairs: list[list[dict]] = []
    current: list[dict] = []
    for msg in messages:
        if msg.get("role") == "user":
            if current:
                pairs.append(current)
            current = [msg]
        else:
            if current:
                current.append(msg)
            # Stray non-user messages at the start get dropped on purpose.
    if current:
        pairs.append(current)

    # 1) Pair-count cap.
    if len(pairs) > max_pairs:
        pairs = pairs[-max_pairs:]

    # 2) Token budget: drop oldest pairs until under budget.
    budget = ctx_size - reserved_tokens
    while pairs:
        total = sum(_estimate_tokens(m.get("content") or "") for pair in pairs for m in pair)
        if total <= budget:
            break
        pairs.pop(0)

    pruned: list[dict] = []
    for pair in pairs:
        pruned.extend(pair)
    return pruned
