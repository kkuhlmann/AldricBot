"""Tests for aldricbot.llm.openai_backend.OpenAIBackend."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aldricbot.llm.conversation_store import ConversationStore
from aldricbot.llm.openai_backend import OpenAIBackend


PERSONA_TEXT = "You are Aldric, a paladin chronicler. Reply only in JSON."


def _make_backend(tmp_path: Path) -> OpenAIBackend:
    store = ConversationStore(
        character_dir=tmp_path,
        ttl_hours=24,
        max_history_pairs=20,
        ctx_size=8192,
    )
    return OpenAIBackend(
        base_url="http://test.invalid",
        model="test-model",
        persona_text=PERSONA_TEXT,
        store=store,
    )


def test_simple_turn_returns_parsed_json(tmp_path, mock_openai_backend):
    """A single completion call with valid JSON returns ok + parsed."""
    payload = {"commands": ["/g hello"], "memory": None, "self_memory": None, "friendliness": 0}
    mock_openai_backend({"content": json.dumps(payload)})

    backend = _make_backend(tmp_path)
    response = backend.invoke("Daemon mode: hi", conversation_key="Fenwick")

    assert response.status == "ok"
    assert response.parsed == payload
    assert response.tool_call_count == 0
    # History was persisted.
    saved = backend._store.load("Fenwick")
    assert any(m.get("role") == "user" for m in saved)
    assert any(m.get("role") == "assistant" for m in saved)


def test_response_format_is_reply_json_schema(tmp_path, mock_openai_backend):
    """LM Studio rejects `json_object`, so the reply shape is sent as a JSON schema."""
    payload = {"commands": ["/g hi"], "memory": None, "self_memory": None, "friendliness": 0}
    mock_openai_backend({"content": json.dumps(payload)})

    backend = _make_backend(tmp_path)
    backend.invoke("hi", conversation_key=None, allow_tools=False)

    response_format = mock_openai_backend.captured["calls"][0]["response_format"]
    assert response_format["type"] == "json_schema"
    schema = response_format["json_schema"]["schema"]
    assert schema["required"] == ["commands"]
    assert set(schema["properties"]) == {
        "commands", "memory", "self_memory", "nickname", "friendliness",
    }


def test_response_format_omitted_when_tools_offered(tmp_path, mock_openai_backend):
    """A forced JSON schema stops LM Studio models from calling tools."""
    payload = {"commands": ["/g hi"], "memory": None, "self_memory": None, "friendliness": 0}
    mock_openai_backend({"content": "no json here"}, {"content": json.dumps(payload)})

    backend = _make_backend(tmp_path)
    response = backend.invoke("hi", conversation_key=None)

    first, retry = mock_openai_backend.captured["calls"]
    assert "tools" in first and "response_format" not in first
    assert "tools" not in retry and retry["response_format"]["type"] == "json_schema"
    assert response.status == "ok"


def test_tool_call_loop_runs_search(tmp_path, mock_openai_backend, mock_search):
    """A tool_call response triggers search, then a final completion."""
    mock_search("Source 1: ICC raid info\n")
    mock_openai_backend(
        {"tool_calls": [("search_web", {"query": "ICC raid"})]},
        {"content": json.dumps({"commands": ["/g ICC awaits"], "memory": None, "self_memory": None, "friendliness": 0})},
    )

    backend = _make_backend(tmp_path)
    response = backend.invoke("Tell me about ICC", conversation_key="Fenwick")

    assert response.status == "ok"
    assert response.tool_call_count == 1
    assert mock_search.captured["calls"][0][0] == "ICC raid"
    # Persisted thread includes the tool exchange.
    saved = backend._store.load("Fenwick")
    assert any(m.get("role") == "tool" for m in saved)


def test_tool_iteration_cap_forces_final_answer(tmp_path, mock_openai_backend, mock_search):
    """After MAX_TOOL_ITERATIONS, tools are disabled and the model must answer."""
    mock_search("dummy")
    # 3 tool-call iterations, then a final answer (the loop's tool_choice='none' branch).
    mock_openai_backend(
        {"tool_calls": [("search_web", {"query": "q1"})]},
        {"tool_calls": [("search_web", {"query": "q2"})]},
        {"tool_calls": [("search_web", {"query": "q3"})]},
        {"content": json.dumps({"commands": ["/g done"], "memory": None, "self_memory": None, "friendliness": 0})},
    )

    backend = _make_backend(tmp_path)
    response = backend.invoke("query", conversation_key="Korvash")

    assert response.status == "ok"
    assert response.tool_call_count == 3
    # Verify the final call had no tools available (forces a final answer).
    final_call = mock_openai_backend.captured["calls"][-1]
    assert "tools" not in final_call


def test_malformed_tool_arguments_retries_once(tmp_path, mock_openai_backend, mock_search):
    """Invalid JSON in tool arguments triggers one retry with a reminder."""
    mock_search("ok")
    mock_openai_backend(
        {"tool_calls": [("search_web", "not valid json {{{")]},
        # After retry reminder, model emits a valid tool call (consumed by retry path),
        # then a final answer.
        {"tool_calls": [("search_web", {"query": "valid"})]},
        {"content": json.dumps({"commands": ["/g ok"], "memory": None, "self_memory": None, "friendliness": 0})},
    )

    backend = _make_backend(tmp_path)
    response = backend.invoke("hi", conversation_key=None)
    assert response.status == "ok"


def test_unparseable_final_content_returns_parse_error(tmp_path, mock_openai_backend):
    """When final content can't be parsed as JSON, status is parse_error after retry."""
    mock_openai_backend(
        {"content": "not json at all"},
        {"content": "still not json"},
    )

    backend = _make_backend(tmp_path)
    response = backend.invoke("hi", conversation_key=None)
    assert response.status == "parse_error"


def test_http_failure_returns_transient_failure(tmp_path, mock_openai_backend):
    """Connection error from the OpenAI client maps to transient_failure."""
    mock_openai_backend({"exception": ConnectionError("boom")})

    backend = _make_backend(tmp_path)
    response = backend.invoke("hi", conversation_key=None)
    assert response.status == "transient_failure"


def test_stateless_call_writes_no_file(tmp_path, mock_openai_backend):
    """conversation_key=None must not create any conversation file."""
    payload = {"commands": ["/g hi"], "memory": None, "self_memory": None, "friendliness": 0}
    mock_openai_backend({"content": json.dumps(payload)})

    backend = _make_backend(tmp_path)
    response = backend.invoke("hi", conversation_key=None)
    assert response.status == "ok"

    convs_dir = tmp_path / "conversations"
    assert not convs_dir.exists() or not any(convs_dir.iterdir())


def test_persona_appears_as_system_message(tmp_path, mock_openai_backend):
    """Each request must inject the persona text as the system message."""
    payload = {"commands": ["/g hi"], "memory": None, "self_memory": None, "friendliness": 0}
    mock_openai_backend({"content": json.dumps(payload)})

    backend = _make_backend(tmp_path)
    backend.invoke("hello", conversation_key="Mira")

    request_messages = mock_openai_backend.captured["calls"][0]["messages"]
    assert request_messages[0]["role"] == "system"
    assert PERSONA_TEXT in request_messages[0]["content"]


def test_tools_disabled_when_allow_tools_false(tmp_path, mock_openai_backend):
    """allow_tools=False must omit the tools parameter from the API call."""
    payload = {"commands": ["/g brief"], "memory": None, "self_memory": None, "friendliness": 0}
    mock_openai_backend({"content": json.dumps(payload)})

    backend = _make_backend(tmp_path)
    response = backend.invoke("react", conversation_key=None, allow_tools=False)
    assert response.status == "ok"
    request_kwargs = mock_openai_backend.captured["calls"][0]
    assert "tools" not in request_kwargs


def test_history_replayed_on_subsequent_call(tmp_path, mock_openai_backend):
    """Second turn for same key must include first turn's messages in the request."""
    payload1 = {"commands": ["/g a"], "memory": None, "self_memory": None, "friendliness": 0}
    payload2 = {"commands": ["/g b"], "memory": None, "self_memory": None, "friendliness": 0}
    mock_openai_backend({"content": json.dumps(payload1)}, {"content": json.dumps(payload2)})

    backend = _make_backend(tmp_path)
    backend.invoke("first message", conversation_key="Fenwick")
    backend.invoke("second message", conversation_key="Fenwick")

    second_request = mock_openai_backend.captured["calls"][1]["messages"]
    # Should contain the system prompt + first user + first assistant + second user.
    roles = [m["role"] for m in second_request]
    assert roles[0] == "system"
    assert "first message" in second_request[1]["content"]
    assert "second message" in second_request[-1]["content"]
