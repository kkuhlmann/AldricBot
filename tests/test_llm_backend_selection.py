"""Tests for aldricbot.llm.factory backend wiring."""

from __future__ import annotations

from pathlib import Path

import pytest

from aldricbot.llm.claude_backend import ClaudeBackend
from aldricbot.llm.factory import get_backend
from aldricbot.llm.openai_backend import OpenAIBackend


def _factory_kwargs(state_dir, **overrides):
    base = dict(
        backend_name="claude",
        state_dir=state_dir,
        persona_prompt_path=state_dir / "persona.md",
        persona_text=None,
        claude_model="haiku",
        session_ttl_hours=24,
        llm_url="http://127.0.0.1:1234",
        llm_model="qwen2.5-7b-instruct",
        llm_ctx_size=8192,
        llm_max_history_pairs=20,
    )
    base.update(overrides)
    return base


def test_factory_claude_returns_claude_backend(tmp_path):
    backend = get_backend(**_factory_kwargs(tmp_path, backend_name="claude"))
    assert isinstance(backend, ClaudeBackend)
    assert backend.name == "claude"
    assert backend.needs_keepalive is True


def test_factory_openai_returns_openai_backend(tmp_path):
    backend = get_backend(**_factory_kwargs(
        tmp_path,
        backend_name="openai",
        persona_text="persona",
    ))
    assert isinstance(backend, OpenAIBackend)
    assert backend.name == "openai"
    assert backend.needs_keepalive is False


def test_factory_openai_without_persona_text_raises(tmp_path):
    with pytest.raises(ValueError, match="persona_text"):
        get_backend(**_factory_kwargs(tmp_path, backend_name="openai", persona_text=None))


def test_factory_openai_without_model_raises(tmp_path):
    with pytest.raises(ValueError, match="llm_model|--llm-model"):
        get_backend(**_factory_kwargs(
            tmp_path,
            backend_name="openai",
            persona_text="persona",
            llm_model="",
        ))


def test_factory_openai_with_none_model_raises(tmp_path):
    with pytest.raises(ValueError, match="llm_model|--llm-model"):
        get_backend(**_factory_kwargs(
            tmp_path,
            backend_name="openai",
            persona_text="persona",
            llm_model=None,
        ))


def test_factory_unknown_backend_raises(tmp_path):
    with pytest.raises(ValueError, match="Unknown backend"):
        get_backend(**_factory_kwargs(tmp_path, backend_name="bogus"))
