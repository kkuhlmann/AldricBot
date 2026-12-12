"""Tests for the direct Claude API backend."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import anthropic
import httpx2
import pytest

from aldricbot.llm.anthropic_backend import AnthropicBackend
from aldricbot.llm.factory import get_backend

REPLY = json.dumps({"commands": ["/g Aye."]})


def _response(text=REPLY, stop_reason="end_turn", blocks=None):
    if blocks is None:
        blocks = [SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(content=blocks, stop_reason=stop_reason)


@pytest.fixture
def client(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr("anthropic.Anthropic", MagicMock(return_value=fake))
    return fake


def _backend(tmp_path, **kwargs):
    return AnthropicBackend(
        api_key="test-key", persona_text="persona", state_dir=tmp_path, **kwargs
    )


def test_invoke_sends_persona_and_search_tool(client, tmp_path):
    client.messages.create.return_value = _response()

    result = _backend(tmp_path).invoke("hello")

    assert result.status == "ok"
    assert result.parsed == {"commands": ["/g Aye."]}
    assert result.used_backend == "anthropic"
    kwargs = client.messages.create.call_args.kwargs
    assert kwargs["model"] == "claude-haiku-5-5"
    assert kwargs["system"][0]["text"] == "persona"
    assert kwargs["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert kwargs["output_config"] == {"effort": "low"}
    assert kwargs["tools"][0]["type"] == "web_search_20260318"


def test_no_tools_when_disallowed(client, tmp_path):
    client.messages.create.return_value = _response()
    _backend(tmp_path).invoke("hello", allow_tools=False)
    assert "tools" not in client.messages.create.call_args.kwargs


def test_larger_models_use_refusal_fallback(client, tmp_path):
    client.beta.messages.create.return_value = _response()

    result = _backend(tmp_path, model="sonnet").invoke("hello")

    assert result.status == "ok"
    kwargs = client.beta.messages.create.call_args.kwargs
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["fallbacks"] == "default"
    assert kwargs["betas"] == ["server-side-fallback-2026-07-01"]


def test_history_is_kept_per_conversation(client, tmp_path):
    client.messages.create.return_value = _response()
    backend = _backend(tmp_path)

    backend.invoke("first", conversation_key="Fenwick")
    backend.invoke("second", conversation_key="Fenwick")

    messages = client.messages.create.call_args.kwargs["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[0]["content"] == "first"
    assert messages[1]["content"] == REPLY
    assert (tmp_path / "anthropic" / "conversations" / "Fenwick.json").exists()

    backend.reset_conversation("Fenwick")
    backend.invoke("third", conversation_key="Fenwick")
    assert len(client.messages.create.call_args.kwargs["messages"]) == 1


def test_pause_turn_is_resumed(client, tmp_path):
    search = SimpleNamespace(type="server_tool_use")
    client.messages.create.side_effect = [
        _response(stop_reason="pause_turn", blocks=[search]),
        _response(),
    ]

    result = _backend(tmp_path).invoke("hello")

    assert result.status == "ok"
    assert result.tool_call_count == 1
    messages = client.messages.create.call_args.kwargs["messages"]
    assert messages[-1] == {"role": "assistant", "content": [search]}


def test_endless_pause_turn_is_transient(client, tmp_path):
    client.messages.create.return_value = _response(stop_reason="pause_turn", blocks=[])
    result = _backend(tmp_path).invoke("hello")
    assert result.status == "transient_failure"
    assert client.messages.create.call_count == 4


def test_unparseable_reply_is_retried_once(client, tmp_path):
    client.messages.create.side_effect = [_response("no json"), _response()]
    result = _backend(tmp_path).invoke("hello", conversation_key="Fenwick")
    assert result.status == "ok"
    assert client.messages.create.call_count == 2


def test_still_unparseable_is_parse_error_and_not_saved(client, tmp_path):
    client.messages.create.return_value = _response("no json")
    result = _backend(tmp_path).invoke("hello", conversation_key="Fenwick")
    assert result.status == "parse_error"
    assert result.text == "no json"
    assert not (tmp_path / "anthropic").exists()


def test_refusal_is_parse_error_without_retry(client, tmp_path):
    client.messages.create.return_value = _response(stop_reason="refusal", blocks=[])
    result = _backend(tmp_path).invoke("hello")
    assert result.status == "parse_error"
    assert client.messages.create.call_count == 1


def _status_error(cls, code):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("boom", response=httpx2.Response(code, request=request), body=None)


@pytest.mark.parametrize("cls, code, status", [
    (anthropic.AuthenticationError, 401, "auth_error"),
    (anthropic.PermissionDeniedError, 403, "auth_error"),
    (anthropic.RateLimitError, 429, "transient_failure"),
])
def test_api_errors_are_mapped(client, tmp_path, cls, code, status):
    client.messages.create.side_effect = _status_error(cls, code)
    assert _backend(tmp_path).invoke("hello").status == status


def test_health_check(client, tmp_path):
    backend = _backend(tmp_path)
    assert backend.health_check() is True
    client.models.retrieve.assert_called_with("claude-haiku-5-5")
    client.models.retrieve.side_effect = _status_error(anthropic.AuthenticationError, 401)
    assert backend.health_check() is False


def _factory_kwargs(tmp_path, **overrides):
    base = dict(
        backend_name="anthropic", state_dir=tmp_path, persona_prompt_path=None,
        persona_text="persona", claude_model=None, session_ttl_hours=24,
        llm_url="", llm_model="", llm_ctx_size=8192, llm_max_history_pairs=20,
        anthropic_api_key="test-key",
    )
    base.update(overrides)
    return base


def test_factory_builds_anthropic_backend(client, tmp_path):
    assert isinstance(get_backend(**_factory_kwargs(tmp_path)), AnthropicBackend)


@pytest.mark.parametrize("override, match", [
    ({"anthropic_api_key": None}, "ALDRICBOT_ANTHROPIC_API_KEY"),
    ({"persona_text": None}, "persona"),
])
def test_factory_requires_key_and_persona(client, tmp_path, override, match):
    with pytest.raises(ValueError, match=match):
        get_backend(**_factory_kwargs(tmp_path, **override))
