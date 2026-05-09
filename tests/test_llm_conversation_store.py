"""Tests for aldricbot.llm.conversation_store."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from aldricbot.llm.conversation_store import (
    ConversationStore,
    _path_for,
    prune_messages,
)


def _make_store(tmp_path: Path, *, ttl_hours: int = 24, max_pairs: int = 20, ctx_size: int = 8192) -> ConversationStore:
    return ConversationStore(
        character_dir=tmp_path,
        ttl_hours=ttl_hours,
        max_history_pairs=max_pairs,
        ctx_size=ctx_size,
    )


def test_load_missing_returns_empty(tmp_path):
    store = _make_store(tmp_path)
    assert store.load("Nobody") == []


def test_save_and_load_round_trip(tmp_path):
    store = _make_store(tmp_path)
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    store.save("Fenwick", messages)

    loaded = store.load("Fenwick")
    assert loaded == messages


def test_expired_file_renamed_and_returns_empty(tmp_path):
    store = _make_store(tmp_path, ttl_hours=24)
    store.save("Fenwick", [{"role": "user", "content": "hi"}])

    # Backdate last_used by hand to >24h ago.
    path = _path_for(tmp_path / "conversations", "Fenwick")
    data = json.loads(path.read_text())
    data["last_used_ts"] = time.time() - (25 * 3600)
    path.write_text(json.dumps(data))

    loaded = store.load("Fenwick")
    assert loaded == []
    expired = list((tmp_path / "conversations").glob("Fenwick.json.expired-*"))
    assert len(expired) == 1


def test_corrupt_file_renamed_and_returns_empty(tmp_path):
    store = _make_store(tmp_path)
    convs_dir = tmp_path / "conversations"
    convs_dir.mkdir(parents=True, exist_ok=True)
    bad = convs_dir / "Fenwick.json"
    bad.write_text("{ not valid json")

    loaded = store.load("Fenwick")
    assert loaded == []
    corrupt = list(convs_dir.glob("Fenwick.json.corrupt-*"))
    assert len(corrupt) == 1


def test_save_preserves_created_timestamp(tmp_path):
    store = _make_store(tmp_path)
    store.save("F", [{"role": "user", "content": "first"}])
    path = _path_for(tmp_path / "conversations", "F")
    first_created = json.loads(path.read_text())["created_ts"]

    time.sleep(0.01)
    store.save("F", [{"role": "user", "content": "second"}])
    second_created = json.loads(path.read_text())["created_ts"]
    assert first_created == second_created


def test_delete_removes_file(tmp_path):
    store = _make_store(tmp_path)
    store.save("F", [{"role": "user", "content": "x"}])
    assert store.delete("F") is True
    assert store.delete("F") is False  # idempotent: returns False on missing


def test_prune_messages_caps_to_max_pairs():
    msgs = []
    for i in range(50):
        msgs.append({"role": "user", "content": f"u{i}"})
        msgs.append({"role": "assistant", "content": f"a{i}"})
    pruned = prune_messages(msgs, max_pairs=10, ctx_size=100_000)
    # Should keep last 10 pairs = 20 messages.
    assert len(pruned) == 20
    assert pruned[0]["content"] == "u40"
    assert pruned[-1]["content"] == "a49"


def test_prune_messages_keeps_tool_messages_with_assistant():
    """Pruning a pair must include its tool messages."""
    msgs = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "name": "search_web", "content": "result"},
        {"role": "assistant", "content": "final"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "ok"},
    ]
    pruned = prune_messages(msgs, max_pairs=1, ctx_size=100_000)
    # Last pair is u2/assistant; tool messages from earlier pair must be dropped.
    contents = [(m["role"], m.get("content")) for m in pruned]
    assert contents == [("user", "u2"), ("assistant", "ok")]


def test_prune_messages_drops_oldest_when_over_token_budget():
    long_text = "x" * 4000  # ~1300 tokens by our 3-char heuristic.
    msgs = []
    for i in range(10):
        msgs.append({"role": "user", "content": long_text})
        msgs.append({"role": "assistant", "content": long_text})
    # ctx_size 8192 with 1500 reserved leaves 6692; each pair ~ 2*1333 = 2666 tokens.
    # Should drop pairs until total fits.
    pruned = prune_messages(msgs, max_pairs=20, ctx_size=8192)
    # Some content was dropped.
    assert len(pruned) < len(msgs)
