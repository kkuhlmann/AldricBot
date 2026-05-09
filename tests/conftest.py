"""Shared fixtures for AldricBot tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from aldricbot import memory
from aldricbot.events import EventContext
from aldricbot.llm.claude_backend import ClaudeBackend

CHARACTER_NAME = "Aldric"


# ── Filesystem isolation ────────────────────────────────────────


@pytest.fixture(autouse=True)
def tmp_state_dir(tmp_path, monkeypatch):
    """Redirect all memory/state paths to a per-test temp directory."""
    guildmates_dir = tmp_path / "guildmates"
    guildmates_dir.mkdir()

    monkeypatch.setattr("aldricbot.memory.STATE_DIR", tmp_path)
    monkeypatch.setattr("aldricbot.memory.GUILDMATES_DIR", guildmates_dir)
    monkeypatch.setattr("aldricbot.memory.SERVER_MEMORY_FILE", tmp_path / "server_memory.json")
    monkeypatch.setattr("aldricbot.memory.SELF_MEMORY_FILE", tmp_path / "self_memory.json")
    monkeypatch.setattr("aldricbot.memory.HIDE_AND_SEEK_FILE", tmp_path / "hide_and_seek.json")

    monkeypatch.setattr("aldricbot.events.STATE_DIR", tmp_path)
    monkeypatch.setattr("aldricbot.events.LAST_EVENT_TIME_FILE", tmp_path / "last_event_time.txt")

    return tmp_path


# ── Input control mocks ─────────────────────────────────────────


@pytest.fixture
def mock_send_chat(monkeypatch):
    """Mock keyboard input — capture sent chat commands without typing."""
    mock = MagicMock()
    monkeypatch.setattr("aldricbot.input_control.send_chat_command", mock)
    monkeypatch.setattr("aldricbot.input_control._activate_wow_window", lambda: None)
    return mock


# ── Claude subprocess mock ───────────────────────────────────────


@pytest.fixture
def mock_claude(monkeypatch):
    """Mock subprocess.run in the claude backend module.

    Returns a callable: mock_claude(stdout, stderr="", returncode=0)
    that configures what the next Claude call will return.
    The underlying MagicMock is available as mock_claude.mock.
    """
    mock = MagicMock()
    monkeypatch.setattr("aldricbot.llm.claude_backend.subprocess.run", mock)

    def configure(stdout: str, stderr: str = "", returncode: int = 0):
        mock.return_value = subprocess.CompletedProcess(
            args=["claude"], returncode=returncode, stdout=stdout, stderr=stderr,
        )
        return mock

    configure.mock = mock
    return configure


# ── OpenAI backend / search mocks ────────────────────────────────


@pytest.fixture
def mock_search(monkeypatch):
    """Mock the web search function. Returns a callable to set the next return value."""
    captured = {"calls": [], "return_value": "No relevant results."}

    def fake_search(query, max_results=5):
        captured["calls"].append((query, max_results))
        return captured["return_value"]

    monkeypatch.setattr("aldricbot.web_search.search_web", fake_search)

    def configure(value: str = "Search results here", *, calls=None):
        captured["return_value"] = value
        if calls is not None:
            captured["calls"] = calls
        return captured

    configure.captured = captured
    return configure


def _make_openai_message(content=None, tool_calls=None):
    """Build a minimal OpenAI-style chat completion message namespace."""
    from types import SimpleNamespace
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    return msg


def _make_openai_tool_call(call_id, name, arguments):
    from types import SimpleNamespace
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


@pytest.fixture
def mock_openai_backend(monkeypatch):
    """Mock the OpenAI client used by OpenAIBackend.

    Returns a callable that configures the queue of responses to return on
    successive chat.completions.create() calls. Each item in `responses` is a
    dict with optional 'content' (str), 'tool_calls' (list of (name, args_dict)),
    or 'exception' (Exception to raise).
    """
    captured = {"calls": [], "responses": []}

    class _FakeCompletions:
        def create(self, **kwargs):
            captured["calls"].append(kwargs)
            if not captured["responses"]:
                raise RuntimeError("mock_openai_backend: no more queued responses")
            spec = captured["responses"].pop(0)
            if "exception" in spec:
                raise spec["exception"]
            content = spec.get("content")
            tool_specs = spec.get("tool_calls") or []
            tool_calls = []
            for i, (name, args) in enumerate(tool_specs):
                args_str = args if isinstance(args, str) else json.dumps(args)
                tool_calls.append(_make_openai_tool_call(f"call_{i}", name, args_str))
            from types import SimpleNamespace
            choice = SimpleNamespace(
                message=_make_openai_message(content=content, tool_calls=tool_calls or None),
                finish_reason="stop" if not tool_calls else "tool_calls",
            )
            return SimpleNamespace(choices=[choice])

    class _FakeChat:
        def __init__(self):
            self.completions = _FakeCompletions()

    class _FakeOpenAI:
        def __init__(self, *args, **kwargs):
            self.chat = _FakeChat()

    monkeypatch.setattr("openai.OpenAI", _FakeOpenAI)

    def configure(*responses):
        captured["responses"] = list(responses)
        captured["calls"] = []
        return captured

    configure.captured = captured
    return configure


# ── Message factories ────────────────────────────────────────────


@pytest.fixture
def make_msg():
    """Factory for building addon message dicts."""

    def _make(
        msg_type: str,
        sender: str,
        body: str,
        time: float = 1000.0,
        **kwargs,
    ) -> dict:
        if msg_type == "login":
            text = sender
        elif msg_type == "levelup":
            text = f"{sender}:{body}"
        elif msg_type == "achievement":
            text = f"{sender}: {body}"
        elif msg_type == "trade_complete":
            text = sender
        else:
            # guild, party, raid, whisper
            text = f"{sender}: {body}"

        msg = {"type": msg_type, "text": text, "time": time}
        for key in ("senderClass", "senderLevel", "senderZone", "senderRank", "senderNote", "senderOfficerNote"):
            if key in kwargs:
                msg[key] = kwargs[key]
        return msg

    return _make


# ── Context factory ──────────────────────────────────────────────


@pytest.fixture
def default_ctx(tmp_path):
    """Default EventContext wired with a ClaudeBackend.

    Tests using mock_claude (which patches subprocess.run inside claude_backend)
    will route their assertions through ClaudeBackend.invoke transparently.
    """
    backend = ClaudeBackend(
        state_dir=tmp_path,
        persona_prompt_path=None,
        model="haiku",
        session_ttl_hours=24,
    )
    return EventContext(
        auth_ok=True,
        admin_name=None,
        character_name=CHARACTER_NAME,
        backend=backend,
    )


# ── Guildmate seeding ────────────────────────────────────────────


@pytest.fixture
def seed_guildmate():
    """Factory to pre-populate a guildmate memory file."""

    def _seed(name: str, summary: str = "", **extra) -> dict:
        data = {
            "name": name,
            "first_seen": "2026-03-01",
            "last_seen": "2026-03-11",
            "times_spoken": 3,
            "summary": summary,
            **extra,
        }
        memory.save_guildmate(name, data)
        return data

    return _seed
