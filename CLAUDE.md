# AldricBot - WoW RP Companion

An AI-powered RP companion for World of Warcraft (ChromieCraft WotLK 3.3.5a). A customizable in-character bot that chats with guildmates, remembers everyone it meets, reacts to logins and achievements, and idles with personality — powered by Claude.

## Project Structure

```
AldricBotAddon/       WoW addon (copy into Interface/AddOns/)
  AldricBotAddon.toc  Addon manifest
  AldricBotAddon.lua  Message capture, state export, command execution
aldricbot/            Python package
  calendar.py         WotLK seasonal event schedule and season computation
  chat_handler.py     Chat message handling — command parsing, backend dispatch, memory updates
  config.py           Environment config and SavedVariables path
  events.py           Event dispatch system — logins, achievements, level-ups
  input_control.py    Keyboard simulation (pynput)
  llm/                LLM backend abstraction — Claude CLI, Claude API and OpenAI-compatible backends
    base.py           LLMBackend ABC and LLMResponse dataclass
    claude_backend.py ClaudeBackend (wraps `claude -p` subprocess)
    anthropic_backend.py AnthropicBackend (Claude Messages API with an API key)
    openai_backend.py OpenAIBackend (HTTP to any OpenAI-compatible server, e.g. LM Studio)
    factory.py        get_backend() — builds the configured backend from CLI args
    conversation_store.py  Per-guildmate messages[] persistence (openai and anthropic backends)
  lua_io.py           Lua SavedVariables parser
  memory.py           Guildmate and server memory I/O
  persona.py          Persona loading, persona prompt rendering, emote/response accessors
  trade_handler.py    Hide-and-seek trade completion handler
  web_search.py       ddgs search + trafilatura helpers (used by openai backend tools)
personas/             Character persona definitions
  aldric.yaml         Default persona — Aldric the paladin chronicler
  class_personalities.yaml  Class-specific speaking styles
tests/                Test suite
daemon.py             Background daemon — game loop, event dispatch, Claude dispatch
persona_prompt.md.j2          Jinja2 template for persona prompt (rendered to persona_prompt.md at runtime)
.env.sample           Environment variable reference
```

## How the System Works

Communication happens through a WoW SavedVariables file. Each cycle:
1. `do_game_cycle()` sends `/reload` to WoW and reads fresh game state
2. `EventDispatcher` dispatches messages/events to registered handlers
3. Handlers invoke the configured `LLMBackend` (Claude via `claude -p`, the Claude API, or any OpenAI-compatible server such as LM Studio) for AI responses
4. Responses are sent back to WoW via keyboard simulation
5. Repeat from step 1

Each reload cycle takes ~10 seconds.

## LLM Backends

The `LLMBackend` ABC in `aldricbot/llm/base.py` defines a single `invoke(prompt, conversation_key, allow_tools, timeout) -> LLMResponse` interface. Three implementations exist:

- **`ClaudeBackend`** — shells out to `claude -p`, reusing the existing session-continuity mechanism (`--continue` and `--system-prompt-file`). `conversation_key` is ignored; Claude maintains continuity globally.
- **`AnthropicBackend`** — calls the Claude Messages API with `ALDRICBOT_ANTHROPIC_API_KEY` (or `ANTHROPIC_API_KEY`). Web search is Anthropic's server tool. Persists per-guildmate user/reply text under `anthropic/conversations/`.
- **`OpenAIBackend`** — talks to any OpenAI-compatible chat completions server (LM Studio is the default target; llama.cpp `llama-server`, vLLM, Ollama OpenAI mode also work). Uses native tool calling for web search and persists per-guildmate `messages[]` arrays so context survives across tool/search exchanges. On calls without tools (including the parse-error retry), sends the reply shape as a `json_schema` `response_format`; a forced schema stops models from calling tools.

Backend selection is made by `daemon.py` via `--backend claude|anthropic|openai`. When a backend fails (transient/auth/parse error), the per-call site handles it directly via the existing pre-written response pools (LOGIN_GREETINGS, ACHIEVEMENT_REACTIONS, etc.) — no automatic Claude failover.

## Persona System

The bot uses a persona YAML file and a Jinja2 template to generate `persona_prompt.md` — the system prompt passed to `claude -p` at runtime. This keeps character definition separate from bot behavior logic.

```
personas/aldric.yaml  ──┐
                        ├──▶  persona.py  ──▶  persona_prompt.md
persona_prompt.md.j2  ──────────┘
```

`render_claude_md()` in `persona.py` combines them. The daemon calls this at startup when `--persona` is provided. The rendered file is passed to every `claude -p` invocation via `--system-prompt-file`. For the anthropic and openai backends, the same rendered text is sent as the system prompt on each API call.

## Game Loop

```
Initialize:
    dispatcher = EventDispatcher(ChatHandler, LoginHandler, AchievementHandler, LevelUpHandler)
    cycle = 0
    next_emote_cycle = random(48..72)       # 8-12 min at 10s/cycle
    next_proactive_cycle = random(720..1440) # 2-4 hours

while running:
    state = do_game_cycle()       # /reload + wait 10s + read state
    cycle += 1

    # Dispatch all messages and events to handlers
    auth_ok, had_messages = dispatcher.dispatch(state, context)
    if had_messages: reset emote and proactive timers

    # Idle emotes — subtle in-character actions when quiet
    if no messages and cycle >= next_emote_cycle:
        send_chat_command(random emote)
        next_emote_cycle = cycle + random(48..72)

    # Proactive RP — unprompted guild chat when idle for a long time
    if no messages and cycle >= next_proactive_cycle:
        invoke Claude for a brief musing in guild chat
        next_proactive_cycle = cycle + random(720..1440)

    # Anti-AFK sit/stand every ~5 minutes
    if no messages and cycle % 30 == 0:
        send_chat_command("/stand")
        sleep(1)
        send_chat_command("/sit")

    # No combat. Never target, attack, or engage enemies.
```

## Movement

Movement uses keyboard simulation (not SavedVariables), so it works independently:
- `move_forward(duration)` / `move_backward(duration)` - walk in seconds
- `turn_left(duration)` / `turn_right(duration)` - turn (~0.45s = 90 degrees)
- `jump()` - jump

## Development

Run tests with the project virtualenv:
```
.venv/bin/python -m pytest tests/ -v
```

## Trade Architecture

`SetTradeMoney()` and `/click TradeFrameTradeButton` must be sent from the daemon via `/script` chat commands — not from the Lua addon. WoW protected functions don't work reliably from addon context. See commit 40256f2.

## Maintenance

After any change to commands, flags, project structure, or user-facing behavior, check that `README.md` is still accurate and update it if needed. The README is the primary user-facing documentation.
