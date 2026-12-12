"""LLM backend abstraction for AldricBot.

Three implementations:
- ClaudeBackend: shells out to the `claude -p` CLI (existing behavior).
- AnthropicBackend: Claude Messages API with an API key.
- OpenAIBackend: HTTP to any OpenAI-compatible server (LM Studio, llama.cpp, Ollama OpenAI mode, etc).

Backend selection happens via daemon CLI flags / env vars, see factory.get_backend.
"""

from aldricbot.llm.base import LLMBackend, LLMResponse

__all__ = ["LLMBackend", "LLMResponse", "get_backend"]


def get_backend(*args, **kwargs):
    """Lazy import to avoid circular dependencies during package init."""
    from aldricbot.llm.factory import get_backend as _impl
    return _impl(*args, **kwargs)
