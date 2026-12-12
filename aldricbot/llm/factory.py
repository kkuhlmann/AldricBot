"""Build a configured LLMBackend from CLI args / environment.

Routing:
    --backend claude  → ClaudeBackend.
    --backend anthropic → AnthropicBackend (Claude API with an API key).
    --backend openai  → OpenAIBackend (talks to any OpenAI-compatible server,
                        e.g. LM Studio).
"""

from __future__ import annotations

from pathlib import Path

from aldricbot.llm.base import LLMBackend
from aldricbot.llm.claude_backend import ClaudeBackend


def get_backend(
    *,
    backend_name: str,
    state_dir: Path,
    persona_prompt_path: Path | None,
    persona_text: str | None,
    claude_model: str | None,
    session_ttl_hours: int,
    llm_url: str,
    llm_model: str,
    llm_ctx_size: int,
    llm_max_history_pairs: int,
    anthropic_api_key: str | None = None,
    llm_api_key: str | None = None,
) -> LLMBackend:
    """Construct the configured backend for the daemon."""
    if backend_name == "claude":
        return ClaudeBackend(
            state_dir=state_dir,
            persona_prompt_path=persona_prompt_path,
            model=claude_model,
            session_ttl_hours=session_ttl_hours,
        )

    if backend_name == "anthropic":
        if persona_text is None:
            raise ValueError("backend=anthropic requires persona_text (pass --persona)")
        if not anthropic_api_key:
            raise ValueError(
                "backend=anthropic requires ALDRICBOT_ANTHROPIC_API_KEY or ANTHROPIC_API_KEY"
            )
        from aldricbot.llm.anthropic_backend import AnthropicBackend

        return AnthropicBackend(
            api_key=anthropic_api_key,
            persona_text=persona_text,
            state_dir=state_dir,
            model=claude_model,
            session_ttl_hours=session_ttl_hours,
            max_history_pairs=llm_max_history_pairs,
        )

    if backend_name != "openai":
        raise ValueError(f"Unknown backend: {backend_name}")

    if persona_text is None:
        raise ValueError("backend=openai requires persona_text (load via persona.render_claude_md)")

    if not llm_model:
        raise ValueError("backend=openai requires --llm-model or ALDRICBOT_LLM_MODEL")

    from aldricbot.llm.conversation_store import ConversationStore
    from aldricbot.llm.openai_backend import OpenAIBackend

    store = ConversationStore(
        character_dir=state_dir,
        ttl_hours=session_ttl_hours,
        max_history_pairs=llm_max_history_pairs,
        ctx_size=llm_ctx_size,
    )

    return OpenAIBackend(
        base_url=llm_url,
        model=llm_model,
        persona_text=persona_text,
        store=store,
        api_key=llm_api_key,
    )
