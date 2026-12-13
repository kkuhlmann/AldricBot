"""Claude CLI backend wrapper.

Wraps `claude -p` invocations behind the LLMBackend interface.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from aldricbot.llm.base import LLMBackend, LLMResponse


# ── Module-level helpers ─────────────────────────────────────────────


def _session_is_valid(session_file: Path, ttl_hours: int) -> bool:
    try:
        start = float(session_file.read_text().strip())
        return (time.time() - start) < ttl_hours * 3600
    except (FileNotFoundError, ValueError, OSError):
        return False


def _refresh_session(session_file: Path) -> None:
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(str(time.time()))


def _build_claude_cmd(
    *,
    model: str | None,
    session_ttl_hours: int,
    session_file: Path,
    persona_prompt_path: Path | None,
    allow_tools: bool = True,
) -> list[str]:
    cmd = ["claude", "-p"]
    if allow_tools:
        cmd.extend(["--allowedTools", "WebSearch"])
    if model:
        cmd.extend(["--model", model])
    if _session_is_valid(session_file, session_ttl_hours):
        cmd.append("--continue")
    else:
        _refresh_session(session_file)
        if persona_prompt_path and persona_prompt_path.exists():
            cmd.extend(["--system-prompt-file", str(persona_prompt_path)])
    return cmd


def _run_claude(
    prompt: str,
    *,
    model: str | None = None,
    session_ttl_hours: int = 24,
    session_file: Path,
    persona_prompt_path: Path | None = None,
    timeout: int = 60,
    allow_tools: bool = True,
) -> subprocess.CompletedProcess | None:
    """Run `claude -p` as a subprocess and return the CompletedProcess (or None on error)."""
    cmd = _build_claude_cmd(
        model=model,
        session_ttl_hours=session_ttl_hours,
        session_file=session_file,
        persona_prompt_path=persona_prompt_path,
        allow_tools=allow_tools,
    )
    cmd.append(prompt)
    try:
        return subprocess.run(cmd, timeout=timeout, check=False, capture_output=True, text=True)
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        return None
    except Exception:
        return None


# ── ClaudeBackend ─────────────────────────────────────────────────────


class ClaudeBackend(LLMBackend):
    """LLMBackend implementation using the `claude -p` CLI."""

    name = "claude"
    needs_keepalive = True

    def __init__(
        self,
        *,
        state_dir: Path,
        persona_prompt_path: Path | None,
        model: str | None = None,
        session_ttl_hours: int = 24,
        default_timeout: int = 60,
    ):
        self._state_dir = state_dir
        self._session_file = state_dir / "session_start.txt"
        self._persona_prompt_path = persona_prompt_path
        self._model = model
        self._session_ttl_hours = session_ttl_hours
        self._default_timeout = default_timeout

    def invoke(
        self,
        prompt: str,
        *,
        conversation_key: str | None = None,
        timeout: int = 60,
        allow_tools: bool = True,
    ) -> LLMResponse:
        # conversation_key is ignored — Claude maintains continuity via --continue.
        start = time.time()
        effective_timeout = timeout if timeout != 60 else self._default_timeout
        result = _run_claude(
            prompt,
            model=self._model,
            session_ttl_hours=self._session_ttl_hours,
            session_file=self._session_file,
            persona_prompt_path=self._persona_prompt_path,
            timeout=effective_timeout,
            allow_tools=allow_tools,
        )
        duration = time.time() - start

        if result is None:
            return LLMResponse(
                status="transient_failure",
                text="",
                used_backend="claude",
                duration_seconds=duration,
            )

        # Lazy imports to avoid circular dependency with events.py.
        from aldricbot.events import _is_auth_error, _parse_json_response

        if _is_auth_error(result):
            return LLMResponse(
                status="auth_error",
                text=result.stdout or "",
                stderr=result.stderr or "",
                used_backend="claude",
                duration_seconds=duration,
            )

        text = result.stdout or ""
        parsed = _parse_json_response(text)

        return LLMResponse(
            status="ok",
            text=text,
            parsed=parsed,
            stderr=result.stderr or "",
            used_backend="claude",
            duration_seconds=duration,
        )

    def health_check(self) -> bool:
        """Run `claude auth status` and parse the loggedIn flag."""
        try:
            result = subprocess.run(
                ["claude", "auth", "status"],
                timeout=15,
                check=False,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                return False
            status = json.loads(result.stdout)
            return bool(status.get("loggedIn", False))
        except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return False
        except Exception:
            return False

    def keepalive(self) -> bool:
        """Run a lightweight `claude -p ping` to refresh the OAuth token."""
        from aldricbot.events import _is_auth_error
        try:
            result = subprocess.run(
                ["claude", "-p", "ping"],
                timeout=30,
                check=False,
                capture_output=True,
                text=True,
            )
            if _is_auth_error(result):
                return False
            return True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False
        except Exception:
            return False
