"""Abstract base class and response type for LLM backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class LLMResponse:
    """Normalized response from any backend.

    status:
        "ok" — response generated, parsed available if it was JSON.
        "auth_error" — backend reported an authentication failure (Claude only).
        "transient_failure" — timeout, network error, HTTP 5xx, or similar.
        "parse_error" — backend responded but output could not be parsed.
    """

    status: str
    text: str
    parsed: dict | list | None = None
    stderr: str = ""
    used_backend: str = ""
    tool_call_count: int = 0
    duration_seconds: float = 0.0


class LLMBackend(ABC):
    """Common interface for any LLM backend AldricBot calls."""

    name: str = ""
    needs_keepalive: bool = False

    @abstractmethod
    def invoke(
        self,
        prompt: str,
        *,
        conversation_key: str | None,
        timeout: int = 60,
        allow_tools: bool = True,
    ) -> LLMResponse:
        """Run the model on a prompt.

        conversation_key: identifier for a persistent multi-turn thread (typically
            a guildmate's name). None means stateless one-shot — no history loaded
            or saved.
        allow_tools: if False, the backend must not invoke web search even if the
            model asks for it. Used for short reactions where tool latency would
            blow the budget (event handlers) or where tool use is meaningless
            (forget_server fact lookup).
        """

    @abstractmethod
    def health_check(self) -> bool:
        """Quick liveness probe. Used at daemon startup and periodically."""

    def keepalive(self) -> bool:
        """Periodic keepalive (e.g. token refresh). Default: no-op."""
        return True

    def reset_conversation(self, conversation_key: str) -> None:
        """Drop persisted state for a conversation. Default: no-op."""
