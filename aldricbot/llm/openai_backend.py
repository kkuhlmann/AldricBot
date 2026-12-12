"""OpenAI-compatible LLM backend — talks to any OpenAI-compatible chat completions
endpoint (LM Studio, llama.cpp `llama-server`, vLLM, Ollama OpenAI mode, etc).

Per-conversation messages are persisted to disk so subsequent turns retain
context — context survives across web searches because tool turns are part of
the same persisted thread.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from aldricbot.llm.base import LLMBackend, LLMResponse
from aldricbot.llm.conversation_store import ConversationStore, prune_messages


# ── Tool schema ───────────────────────────────────────────────────────


SEARCH_WEB_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_web",
        "description": (
            "Search the web for WoW lore, NPC, item, recipe, drop, quest, or "
            "mechanic info. Returns concise excerpts from up to 5 sources. Use "
            "for any factual WoW question you are not 100% certain about."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query, e.g. 'WotLK Ulduar Mimiron loot'",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 8,
                    "default": 5,
                },
            },
            "required": ["query"],
        },
    },
}


# The reply object the prompts ask for. Only `commands` is required: event and
# proactive prompts send nothing else.
REPLY_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "reply",
        "schema": {
            "type": "object",
            "properties": {
                "commands": {"type": "array", "items": {"type": "string"}},
                "memory": {"type": ["string", "null"]},
                "self_memory": {"type": ["string", "null"]},
                "nickname": {"type": ["string", "null"]},
                "friendliness": {"type": "integer"},
            },
            "required": ["commands"],
        },
    },
}


MAX_TOOL_ITERATIONS = 3
PARSE_RETRY_REMINDER = (
    "Your previous reply was not valid JSON in the required format. "
    "Output ONLY a JSON object matching the schema — no prose, no code fences."
)
TOOL_ARG_RETRY_REMINDER = (
    "Your previous tool call had invalid JSON in arguments. "
    "Reissue the tool call with valid JSON arguments only."
)


# ── OpenAIBackend ─────────────────────────────────────────────────────


class OpenAIBackend(LLMBackend):
    """LLMBackend implementation backed by an OpenAI-compatible chat completions endpoint."""

    name = "openai"
    needs_keepalive = False

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        persona_text: str,
        store: ConversationStore,
        search_fn: Callable[[str, int], str] | None = None,
        request_timeout: float = 60.0,
        api_key: str | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._persona_text = persona_text
        self._store = store
        self._request_timeout = request_timeout

        if search_fn is None:
            from aldricbot import web_search
            search_fn = web_search.search_web
        self._search_fn = search_fn

        from openai import OpenAI
        self._client = OpenAI(base_url=f"{self._base_url}/v1", api_key=api_key or "not-needed")

    # ── Public API ────────────────────────────────────────────────────

    def invoke(
        self,
        prompt: str,
        *,
        conversation_key: str | None = None,
        timeout: int = 60,
        allow_tools: bool = True,
    ) -> LLMResponse:
        start = time.time()

        # Load history (or [] for stateless calls).
        history = self._store.load(conversation_key) if conversation_key else []
        history = prune_messages(
            history,
            max_pairs=self._store._max_history_pairs,
            ctx_size=self._store._ctx_size,
        )

        new_user_msg = {"role": "user", "content": prompt}
        request_messages = self._build_request_messages(history + [new_user_msg])

        tools = [SEARCH_WEB_TOOL] if allow_tools else None

        try:
            final_text, tool_iterations, accumulated = self._run_tool_loop(
                request_messages,
                tools=tools,
                timeout=timeout,
            )
        except _TransientError as e:
            return LLMResponse(
                status="transient_failure",
                text="",
                stderr=str(e),
                used_backend="openai",
                duration_seconds=time.time() - start,
            )
        except _AuthError as e:
            return LLMResponse(
                status="auth_error",
                text="",
                stderr=str(e),
                used_backend="openai",
                duration_seconds=time.time() - start,
            )

        # Parse final response. On parse failure, retry once with a reminder.
        from aldricbot.events import _parse_json_response
        parsed = _parse_json_response(final_text)
        if parsed is None:
            try:
                final_text, retry_iterations, retry_accumulated = self._run_tool_loop(
                    request_messages + accumulated + [
                        {"role": "user", "content": PARSE_RETRY_REMINDER},
                    ],
                    tools=None,  # no tools on the retry
                    timeout=timeout,
                )
                parsed = _parse_json_response(final_text)
                if parsed is not None:
                    accumulated = accumulated + [
                        {"role": "user", "content": PARSE_RETRY_REMINDER}
                    ] + retry_accumulated
                    tool_iterations += retry_iterations
            except (_TransientError, _AuthError):
                pass

        if parsed is None:
            return LLMResponse(
                status="parse_error",
                text=final_text,
                used_backend="openai",
                tool_call_count=tool_iterations,
                duration_seconds=time.time() - start,
            )

        # Persist on success: original history + new user + everything accumulated
        # in this turn (tool exchanges + final assistant).
        if conversation_key:
            updated = history + [new_user_msg] + accumulated
            self._store.save(conversation_key, updated)

        return LLMResponse(
            status="ok",
            text=final_text,
            parsed=parsed,
            used_backend="openai",
            tool_call_count=tool_iterations,
            duration_seconds=time.time() - start,
        )

    def health_check(self) -> bool:
        try:
            self._client.models.list()
            return True
        except Exception:
            return False

    def reset_conversation(self, conversation_key: str) -> None:
        self._store.delete(conversation_key)

    # ── Tool-call loop ────────────────────────────────────────────────

    def _run_tool_loop(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None,
        timeout: int,
    ) -> tuple[str, int, list[dict]]:
        """Drive the chat completion through tool calls until a final answer.

        Returns (final_assistant_text, iterations, accumulated_messages).
        accumulated_messages includes assistant turns and tool turns from this
        invocation only — the caller's `messages` is not duplicated.
        """
        accumulated: list[dict] = []
        iterations = 0
        # Always keep a working copy that includes accumulated state for the
        # subsequent API call.
        working = list(messages)

        while True:
            tool_choice = "auto" if tools and iterations < MAX_TOOL_ITERATIONS else "none"
            request_tools = tools if tool_choice == "auto" else None

            response = self._call_completion(
                working,
                tools=request_tools,
                tool_choice=tool_choice,
                timeout=timeout,
            )

            choice = response.choices[0]
            msg = choice.message
            tool_calls = getattr(msg, "tool_calls", None) or []

            if not tool_calls:
                # Final assistant turn — record and return.
                final_text = msg.content or ""
                accumulated.append({"role": "assistant", "content": final_text})
                return final_text, iterations, accumulated

            # Validate tool_calls.arguments is parseable JSON.
            invalid_calls = []
            for call in tool_calls:
                try:
                    json.loads(call.function.arguments or "{}")
                except (json.JSONDecodeError, AttributeError):
                    invalid_calls.append(call)

            if invalid_calls:
                # Retry once with a reminder; do NOT persist the malformed turn.
                if iterations == 0:
                    working = list(messages) + [
                        {"role": "user", "content": TOOL_ARG_RETRY_REMINDER},
                    ]
                    iterations = 1
                    continue
                raise _TransientError(f"malformed tool_calls.arguments after retry")

            # Record the assistant tool-calling turn (with tool_calls preserved).
            assistant_record = {
                "role": "assistant",
                "content": msg.content,
                "tool_calls": [
                    {
                        "id": c.id,
                        "type": c.type,
                        "function": {
                            "name": c.function.name,
                            "arguments": c.function.arguments,
                        },
                    }
                    for c in tool_calls
                ],
            }
            accumulated.append(assistant_record)
            working.append(assistant_record)

            # Execute each tool call (in parallel up to 2 at once).
            tool_results = self._execute_tool_calls(tool_calls)
            for tool_msg in tool_results:
                accumulated.append(tool_msg)
                working.append(tool_msg)

            iterations += 1

            if iterations >= MAX_TOOL_ITERATIONS:
                # Force a final, tool-less turn next iteration (handled by tool_choice="none" above).
                pass

    def _execute_tool_calls(self, tool_calls) -> list[dict]:
        """Run all tool_calls (parallel up to 2), return list of `tool` role messages."""
        def run_one(call) -> dict:
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            name = call.function.name
            if name == "search_web":
                query = str(args.get("query", "")).strip()
                max_results = int(args.get("max_results", 5))
                content = self._search_fn(query, max_results)
            else:
                content = f"Unknown tool: {name}"
            return {
                "role": "tool",
                "tool_call_id": call.id,
                "name": name,
                "content": content,
            }

        if len(tool_calls) == 1:
            return [run_one(tool_calls[0])]

        results: list[tuple[int, dict]] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(run_one, c): i for i, c in enumerate(tool_calls)}
            for fut in as_completed(futures):
                idx = futures[fut]
                try:
                    results.append((idx, fut.result()))
                except Exception as e:
                    results.append((idx, {
                        "role": "tool",
                        "tool_call_id": tool_calls[idx].id,
                        "name": tool_calls[idx].function.name,
                        "content": f"Tool execution error: {type(e).__name__}",
                    }))
        results.sort(key=lambda pair: pair[0])
        return [msg for _, msg in results]

    # ── HTTP / OpenAI client ──────────────────────────────────────────

    def _call_completion(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None,
        tool_choice: str,
        timeout: int,
    ):
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": _strip_persisted_only_fields(messages),
            "timeout": timeout,
        }
        if tools:
            # No response_format here: a forced schema stops models calling tools.
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice
        else:
            kwargs["response_format"] = REPLY_RESPONSE_FORMAT

        try:
            return self._client.chat.completions.create(**kwargs)
        except Exception as e:
            # Bucket exceptions: 401/403 → auth; everything else → transient.
            cls_name = type(e).__name__.lower()
            if "auth" in cls_name or "unauth" in cls_name or "forbidden" in cls_name:
                raise _AuthError(str(e))
            raise _TransientError(str(e))

    def _build_request_messages(self, history_plus_new: list[dict]) -> list[dict]:
        """Prepend the persona system message; strip persisted-only fields."""
        return [{"role": "system", "content": self._persona_text}] + history_plus_new


# ── Internal exception types ──────────────────────────────────────────


class _TransientError(Exception):
    pass


class _AuthError(Exception):
    pass


# ── Helpers ───────────────────────────────────────────────────────────


def _strip_persisted_only_fields(messages: list[dict]) -> list[dict]:
    """Drop any non-OpenAI fields (e.g. our 'ts' timestamp) before sending."""
    cleaned: list[dict] = []
    keep = {"role", "content", "tool_calls", "tool_call_id", "name"}
    for m in messages:
        cleaned.append({k: v for k, v in m.items() if k in keep})
    return cleaned
