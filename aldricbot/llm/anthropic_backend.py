"""Claude API backend: calls the Messages API with an API key.

Web search runs on Anthropic's servers. Conversation history is stored per
guildmate as plain user/assistant text.
"""

from __future__ import annotations

import time
from pathlib import Path

import anthropic

from aldricbot.llm.base import LLMBackend, LLMResponse
from aldricbot.llm.conversation_store import ConversationStore, prune_messages


MODELS = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
}
DEFAULT_MODEL = "haiku"

WEB_SEARCH_TOOL = {"type": "web_search_20260318", "name": "web_search", "max_uses": 3}

MAX_TOKENS = 4096
MAX_PAUSE_RESUMES = 3
# Far above what the pair cap normally reaches; a backstop only.
HISTORY_TOKEN_BUDGET = 100_000

PARSE_RETRY_REMINDER = (
    "Your previous reply was not valid JSON in the required format. "
    "Output ONLY a JSON object matching the schema — no prose, no code fences."
)


class AnthropicBackend(LLMBackend):
    """LLMBackend implementation using the Claude Messages API."""

    name = "anthropic"
    needs_keepalive = False

    def __init__(
        self,
        *,
        api_key: str,
        persona_text: str,
        state_dir: Path,
        model: str | None = None,
        session_ttl_hours: int = 24,
        max_history_pairs: int = 20,
    ):
        self._model = MODELS[model or DEFAULT_MODEL]
        self._persona_text = persona_text
        self._max_history_pairs = max_history_pairs
        # Separate folder: the openai backend's history format differs.
        self._store = ConversationStore(
            character_dir=state_dir / "anthropic",
            ttl_hours=session_ttl_hours,
            max_history_pairs=max_history_pairs,
            ctx_size=HISTORY_TOKEN_BUDGET,
        )
        self._client = anthropic.Anthropic(api_key=api_key, max_retries=1)

    # ── Public API ────────────────────────────────────────────────────

    def invoke(
        self,
        prompt: str,
        *,
        conversation_key: str | None = None,
        timeout: int = 60,
        allow_tools: bool = True,
    ) -> LLMResponse:
        # Lazy import to avoid a circular dependency with events.py.
        from aldricbot.events import _parse_json_response

        start = time.time()
        history = self._store.load(conversation_key) if conversation_key else []
        history = prune_messages(
            history,
            max_pairs=self._max_history_pairs,
            ctx_size=HISTORY_TOKEN_BUDGET,
        )
        user_msg = {"role": "user", "content": prompt}
        messages = history + [user_msg]

        def respond(status: str, text: str = "", **extra) -> LLMResponse:
            return LLMResponse(
                status=status,
                text=text,
                used_backend=self.name,
                duration_seconds=time.time() - start,
                **extra,
            )

        try:
            response, content, searches = self._complete(messages, allow_tools, timeout)
            if response.stop_reason == "pause_turn":
                return respond("transient_failure", stderr="search did not finish")
            if response.stop_reason == "refusal":
                return respond("parse_error", stderr="request was refused")

            text = _final_text(response.content)
            parsed = _parse_json_response(text)
            if parsed is None:
                retry_messages = messages + [
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": PARSE_RETRY_REMINDER},
                ]
                response, _, more = self._complete(retry_messages, allow_tools, timeout)
                searches += more
                text = _final_text(response.content)
                parsed = _parse_json_response(text)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            return respond("auth_error", stderr=str(e))
        except anthropic.APIError as e:
            return respond("transient_failure", stderr=str(e))

        if parsed is None:
            return respond("parse_error", text, tool_call_count=searches)

        if conversation_key:
            self._store.save(
                conversation_key,
                history + [user_msg, {"role": "assistant", "content": text}],
            )
        return respond("ok", text, parsed=parsed, tool_call_count=searches)

    def health_check(self) -> bool:
        """Check the API key and model without spending tokens."""
        try:
            self._client.models.retrieve(self._model)
            return True
        except anthropic.APIError:
            return False

    def reset_conversation(self, conversation_key: str) -> None:
        self._store.delete(conversation_key)

    # ── API calls ─────────────────────────────────────────────────────

    def _complete(self, messages: list[dict], allow_tools: bool, timeout: int):
        """Call the API, resuming while a server-side search is paused.

        Returns (last_response, all_content_blocks, search_count).
        """
        content: list = []
        for _ in range(MAX_PAUSE_RESUMES + 1):
            request = messages
            if content:
                request = messages + [{"role": "assistant", "content": list(content)}]
            response = self._create(request, allow_tools, timeout)
            content.extend(response.content)
            if response.stop_reason != "pause_turn":
                break
        searches = sum(1 for block in content if block.type == "server_tool_use")
        return response, content, searches

    def _create(self, messages: list[dict], allow_tools: bool, timeout: int):
        kwargs = {
            "model": self._model,
            "max_tokens": MAX_TOKENS,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low"},
            "system": [{
                "type": "text",
                "text": self._persona_text,
                "cache_control": {"type": "ephemeral"},
            }],
            "messages": messages,
            "timeout": timeout,
        }
        if allow_tools:
            kwargs["tools"] = [WEB_SEARCH_TOOL]
        if self._model == MODELS["haiku"]:
            return self._client.messages.create(**kwargs)
        # Sonnet and Opus can decline a request; let the API pick a fallback model.
        return self._client.beta.messages.create(
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            **kwargs,
        )


def _final_text(blocks: list) -> str:
    """Join the text blocks of the last response."""
    return "".join(block.text for block in blocks if block.type == "text")
