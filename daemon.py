#!/usr/bin/env python3
"""Background daemon for AldricBot.

Manages the WoW game loop continuously without requiring Claude to poll.
- Calls send_reload() every 10 seconds to read fresh game state
- Dispatches chat messages and game events to registered handlers
- Handles anti-AFK sit/stand directly (no Claude needed)

Start:
    WOW_INSTALL_PATH="..." WOW_ACCOUNT_NAME="..." python daemon.py &

Stop:
    kill $(cat ~/.aldricbot/daemon.lock)
"""

from dotenv import load_dotenv

load_dotenv()

import argparse
import json
import os
import random
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from aldricbot import calendar, config, input_control, lua_io, memory
from aldricbot import persona as persona_mod
from aldricbot.chat_handler import ChatHandler
from aldricbot.trade_handler import TradeHandler, complete_hide_and_seek_trade
from aldricbot.events import (
    PERSONA_PROMPT_PATH,
    AchievementHandler,
    EventContext,
    EventDispatcher,
    LevelUpHandler,
    LoginHandler,
    _send_commands,
)

BASE_STATE_DIR = Path.home() / ".aldricbot"
DAEMON_LOCK = BASE_STATE_DIR / "daemon.lock"

# Per-character paths — set by _init_daemon_paths()
STATE_DIR = BASE_STATE_DIR
PROACTIVE_TIME_FILE = STATE_DIR / "next_proactive_cycle.txt"


def _anthropic_api_key() -> str | None:
    """Return the API key for the anthropic backend, preferring the bot's own variable."""
    return os.environ.get("ALDRICBOT_ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")


def _auth_hint(backend_name: str, llm_url: str) -> str:
    """Return what to check when the backend's health check fails."""
    if backend_name == "claude":
        return "Re-authenticate via SSH: claude auth login"
    if backend_name == "anthropic":
        return "Check the API key, its credit balance, and the network"
    return "Confirm the OpenAI-compatible server is reachable at " + llm_url


def _init_daemon_paths(character_name: str) -> None:
    """Reconfigure daemon-level paths for a specific character."""
    global STATE_DIR, PROACTIVE_TIME_FILE
    STATE_DIR = BASE_STATE_DIR / "characters" / character_name
    PROACTIVE_TIME_FILE = STATE_DIR / "next_proactive_cycle.txt"

CYCLE_SECONDS = 10
AFK_SIT_EVERY = 30  # ~5 minutes at 10s per cycle
DEFAULT_SESSION_TTL_HOURS = 24
AUTH_CHECK_INTERVAL = 360  # ~1 hour at 10s/cycle
AUTH_KEEPALIVE_INTERVAL = 4320  # ~12 hours at 10s/cycle

IDLE_EMOTE_MIN_CYCLES = 48  # ~8 min at 10s/cycle
IDLE_EMOTE_MAX_CYCLES = 72  # ~12 min

FAREWELL_EMOTE = "/e closes his journal, tucks it beneath his arm, and walks slowly into the distance."

shutdown_requested = False


def _handle_shutdown_signal(signum, frame):
    """Signal handler for SIGTERM/SIGINT — sets flag for clean exit."""
    global shutdown_requested
    shutdown_requested = True


IDLE_EMOTES = [
    "/e adjusts his journal and dips the quill in ink.",
    "/e rubs his left hand where two fingers used to be.",
    "/e glances toward the horizon, lost in thought.",
    "/e shifts his weight, favoring his good knee.",
    "/e turns a weathered page in his chronicle.",
    "/e pauses, listening to the wind.",
    "/e absently traces the scar along his jaw.",
]

SEASONAL_EMOTES: dict[str, list[str]] = {
    "Winter": [
        "/e winces and rubs his knee — the cold makes it ache.",
        "/e pulls his cloak tighter against the chill.",
        "/e breathes into his hands, watching the frost on his breath.",
    ],
    "Spring": [
        "/e tilts his face toward the sun, savoring its warmth.",
        "/e watches new blossoms stir in the breeze.",
    ],
    "Summer": [
        "/e wipes sweat from his brow beneath the summer sun.",
        "/e seeks the shade, muttering about the heat.",
    ],
    "Autumn": [
        "/e watches the leaves drift down, lost in memory.",
        "/e pulls his journal close as the evening chill settles in.",
    ],
    "Brewfest": [
        "/e sniffs the air — the scent of fresh ale carries far.",
        "/e eyes a passing Brewfest reveler and shakes his head with a faint smile.",
    ],
    "Feast of Winter Veil": [
        "/e glances at the festive decorations with a rare, soft smile.",
        "/e hums a half-remembered Winter Veil carol under his breath.",
    ],
    "Midsummer Fire Festival": [
        "/e watches the midsummer bonfires flicker in the distance.",
    ],
    "Hallow's End": [
        "/e eyes the jack-o'-lanterns warily — he has seen enough real horrors.",
    ],
}

PROACTIVE_MIN_CYCLES = 720  # ~2 hours
PROACTIVE_MAX_CYCLES = 1440  # ~4 hours


def _resolve_bool_flag(cli_value, env_name, default=True):
    """Resolve a boolean flag: CLI overrides env var, env var overrides default."""
    if cli_value is not None:
        return cli_value
    env = os.environ.get(env_name)
    if env is not None:
        return env.lower() in ("true", "1", "yes")
    return default


def _parse_cadence(value, default_min_cycles, default_max_cycles):
    """Parse a 'MIN-MAX' cadence string (in minutes) into (min_cycles, max_cycles).

    Returns (default_min_cycles, default_max_cycles) on invalid input.
    """
    if value is None:
        return default_min_cycles, default_max_cycles
    try:
        parts = value.split("-")
        if len(parts) != 2:
            raise ValueError(f"expected MIN-MAX, got {value!r}")
        min_min, max_min = int(parts[0]), int(parts[1])
        if min_min <= 0 or max_min <= 0 or min_min > max_min:
            raise ValueError(f"invalid range: {min_min}-{max_min}")
        min_cycles = min_min * 60 // CYCLE_SECONDS
        max_cycles = max_min * 60 // CYCLE_SECONDS
        return min_cycles, max_cycles
    except (ValueError, TypeError) as e:
        _log(f"WARNING: Invalid cadence {value!r}: {e} — using defaults")
        return default_min_cycles, default_max_cycles


def _log(msg: str) -> None:
    """Print a timestamped daemon log line."""
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [daemon] {msg}")


def check_auth(backend) -> bool:
    """Check that the configured backend is healthy."""
    try:
        return backend.health_check()
    except Exception as e:
        _log(f"Backend health_check failed: {e}")
        return False


def auth_keepalive(backend) -> bool:
    """Run the backend's keepalive (Claude OAuth token refresh; no-op for openai)."""
    if not getattr(backend, "needs_keepalive", False):
        return True
    try:
        ok = backend.keepalive()
        if ok:
            _log("Backend keepalive: ok")
        return ok
    except Exception as e:
        _log(f"Backend keepalive failed: {e}")
        return False


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description="AldricBot daemon")
    parser.add_argument(
        "--backend",
        default=os.environ.get("ALDRICBOT_BACKEND", "claude"),
        choices=["claude", "anthropic", "openai"],
        help="LLM backend. claude (default) shells out to `claude -p`; "
             "anthropic calls the Claude API with an API key; "
             "openai talks to any OpenAI-compatible server (e.g. LM Studio). "
             "Also via ALDRICBOT_BACKEND.",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("ALDRICBOT_MODEL"),
        choices=["opus", "sonnet", "haiku"],
        help="Claude model (used by the claude and anthropic backends). "
             "Also settable via ALDRICBOT_MODEL env var.",
    )
    parser.add_argument(
        "--session-ttl",
        type=int,
        default=int(os.environ.get("ALDRICBOT_SESSION_TTL", DEFAULT_SESSION_TTL_HOURS)),
        help="Hours before conversation context resets. Also settable via ALDRICBOT_SESSION_TTL env var.",
    )
    parser.add_argument(
        "--admin",
        default=os.environ.get("ALDRICBOT_ADMIN"),
        help="Admin character name for privileged commands. Also settable via ALDRICBOT_ADMIN env var.",
    )
    parser.add_argument(
        "--character",
        default=os.environ.get("ALDRICBOT_CHARACTER", "Aldric"),
        help="Character name for greeting prefix and memory isolation. Also settable via ALDRICBOT_CHARACTER env var.",
    )
    parser.add_argument(
        "--persona",
        default=os.environ.get("ALDRICBOT_PERSONA"),
        help="Path to persona YAML file. Also settable via ALDRICBOT_PERSONA env var.",
    )
    parser.add_argument(
        "--idle-emotes",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable idle emotes. Also settable via ALDRICBOT_IDLE_EMOTES env var.",
    )
    parser.add_argument(
        "--proactive-rp",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable proactive RP messages. Also settable via ALDRICBOT_PROACTIVE_RP env var.",
    )
    parser.add_argument(
        "--emote-cadence",
        type=str,
        default=None,
        help="Idle emote cadence as MIN-MAX in minutes (default: 8-12). Also settable via ALDRICBOT_EMOTE_CADENCE env var.",
    )
    parser.add_argument(
        "--proactive-cadence",
        type=str,
        default=None,
        help="Proactive RP cadence as MIN-MAX in minutes (default: 120-240). Also settable via ALDRICBOT_PROACTIVE_CADENCE env var.",
    )
    parser.add_argument(
        "--llm-url",
        default=os.environ.get("ALDRICBOT_LLM_URL", "http://127.0.0.1:1234"),
        help="Base URL of the OpenAI-compatible server (used with --backend=openai). "
             "Default targets LM Studio's local-server port. Also via ALDRICBOT_LLM_URL.",
    )
    parser.add_argument(
        "--llm-model",
        default=os.environ.get("ALDRICBOT_LLM_MODEL"),
        help="Model identifier sent to the OpenAI-compatible server (e.g. as shown in "
             "LM Studio's loaded-model panel). Required when --backend=openai. "
             "Also via ALDRICBOT_LLM_MODEL.",
    )
    parser.add_argument(
        "--llm-ctx-size",
        type=int,
        default=int(os.environ.get("ALDRICBOT_LLM_CTX_SIZE", "8192")),
        help="Context window size hint for token-budget pruning. Also via ALDRICBOT_LLM_CTX_SIZE.",
    )
    parser.add_argument(
        "--llm-max-history-pairs",
        type=int,
        default=int(os.environ.get("ALDRICBOT_LLM_MAX_HISTORY_PAIRS", "20")),
        help="Max user/assistant pairs to keep per guildmate. Also via ALDRICBOT_LLM_MAX_HISTORY_PAIRS.",
    )
    return parser.parse_args()


def setup():
    """Initialize daemon state directory and lock file."""
    BASE_STATE_DIR.mkdir(exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    DAEMON_LOCK.write_text(str(os.getpid()))


def teardown():
    """Clean up lock file on exit."""
    DAEMON_LOCK.unlink(missing_ok=True)


def send_reload():
    """Send /reload to WoW."""
    input_control.send_reload()


def read_game_state():
    """Read fresh game state from SavedVariables."""
    try:
        path = config.saved_variables_path()
        variables = lua_io.read_saved_variables(path)
        db = variables.get("AldricBotAddonDB", {})
        raw = db.get("lastState")
        state = json.loads(raw) if isinstance(raw, str) else {}
        # Merge persistent trade flag directly from DB — survives OnUpdate timing gaps
        trade_flag = db.get("tradeCompletedWith")
        if trade_flag:
            state["tradeCompletedWith"] = trade_flag
        trade_partner = db.get("tradePartnerName")
        if trade_partner:
            state["tradePartnerName"] = trade_partner
        return state
    except Exception as e:
        _log(f"Error reading game state: {e}")
        return {}


def do_game_cycle():
    """Send /reload to WoW and read fresh game state."""
    try:
        send_reload()
        time.sleep(CYCLE_SECONDS)
        return read_game_state()
    except Exception as e:
        _log(f"Error in game cycle: {e}")
        return {}


def invoke_claude_proactive(
    zone="", sub_zone="", model=None, session_ttl=DEFAULT_SESSION_TTL_HOURS, backend=None
):
    """Generate an unprompted RP message for guild chat via the configured backend.

    Returns False on auth_error (caller should pause); True otherwise (including
    parse failures and pool fallbacks, which are non-fatal).
    """
    location_line = ""
    if zone:
        location_line = f"Current location: {zone}"
        if sub_zone:
            location_line += f" — {sub_zone}"
        location_line += "\n"

    cal_context = calendar.get_calendar_context(datetime.now().date())
    calendar_line = f"{cal_context}\n" if cal_context else ""

    prompt = (
        "Daemon mode: proactive RP.\n"
        "No one has spoken to you recently. Share a brief thought, memory, "
        "or observation in guild chat.\n"
        f"{location_line}"
        f"{calendar_line}"
        "If a seasonal event is active, you may reference it naturally.\n"
        "Keep it to 1-2 sentences. Be natural — a quiet musing, not a speech.\n"
        'Your output MUST be ONLY a JSON object: {"commands": [/g chat command strings]}.\n'
        'Example: {"commands": ["/g The wind carries the scent of pine... '
        'reminds me of the march to Hyjal."]}'
    )

    try:
        response = backend.invoke(prompt, conversation_key=None, allow_tools=True, timeout=60)
    except Exception as e:
        _log(f"Error invoking proactive backend: {e}")
        return True
    if response.stderr:
        _log(f"Proactive backend stderr: {response.stderr}")
    if response.status == "auth_error":
        _log("Auth error detected during proactive backend invocation")
        return False
    if response.status not in ("ok", "parse_error"):
        _log(f"Proactive backend transient failure: {response.stderr or 'unknown'}")
        return True
    _log(f"Proactive backend response: {response.text}")
    parsed = response.parsed
    commands = parsed.get("commands", []) if isinstance(parsed, dict) else None
    if commands:
        _send_commands(commands)
        _log(f"Sent {len(commands)} proactive chat commands")
    else:
        _log(f"Failed to parse proactive response: {response.text}")
    return True



def _random_emote_delay(min_cycles=IDLE_EMOTE_MIN_CYCLES, max_cycles=IDLE_EMOTE_MAX_CYCLES):
    return random.randint(min_cycles, max_cycles)


def _random_proactive_delay(min_cycles=PROACTIVE_MIN_CYCLES, max_cycles=PROACTIVE_MAX_CYCLES):
    return random.randint(min_cycles, max_cycles)


def _load_proactive_cycle(current_cycle, min_cycles=PROACTIVE_MIN_CYCLES, max_cycles=PROACTIVE_MAX_CYCLES):
    try:
        return int(PROACTIVE_TIME_FILE.read_text().strip())
    except (FileNotFoundError, ValueError, OSError):
        return current_cycle + _random_proactive_delay(min_cycles, max_cycles)


def _save_proactive_cycle(cycle):
    PROACTIVE_TIME_FILE.write_text(str(cycle))


def do_afk_sit():
    """Stand then sit to prevent AFK timer."""
    try:
        input_control.send_chat_command("/stand")
        time.sleep(1)
        input_control.send_chat_command("/sit")
    except Exception as e:
        _log(f"Error doing AFK sit/stand: {e}")


def main():
    """Main game loop."""
    args = parse_args()

    if args.backend == "anthropic" and not (args.persona and _anthropic_api_key()):
        print("Error: --backend=anthropic requires --persona and "
              "ALDRICBOT_ANTHROPIC_API_KEY (or ANTHROPIC_API_KEY)", file=sys.stderr)
        sys.exit(2)

    if args.backend == "openai" and not args.llm_model:
        print("Error: --backend=openai requires --llm-model or ALDRICBOT_LLM_MODEL", file=sys.stderr)
        sys.exit(2)

    # Load persona if provided
    persona = None
    persona_text = None
    if args.persona:
        persona = persona_mod.load_persona(args.persona)
        # --character / ALDRICBOT_CHARACTER is the single source of truth for name
        persona["name"] = args.character
        rendered_persona = persona_mod.render_claude_md(persona)
        if args.backend != "claude":
            persona_text = rendered_persona
        _log(f"Persona loaded: {args.character} ({args.persona})")

    # Load emotes from persona (with fallback to module-level defaults)
    idle_emotes = persona_mod.get_idle_emotes(persona) or IDLE_EMOTES
    seasonal_emotes = persona_mod.get_seasonal_emotes(persona) or SEASONAL_EMOTES
    farewell_emote = persona_mod.get_farewell_emote(persona) or FAREWELL_EMOTE

    # Initialize per-character paths before anything else
    from aldricbot import events as events_mod
    memory.init_paths(args.character)
    events_mod.init_paths(args.character)
    _init_daemon_paths(args.character)

    # Resolve passive message settings
    idle_emotes_enabled = _resolve_bool_flag(args.idle_emotes, "ALDRICBOT_IDLE_EMOTES")
    proactive_rp_enabled = _resolve_bool_flag(args.proactive_rp, "ALDRICBOT_PROACTIVE_RP")
    emote_min_cycles, emote_max_cycles = _parse_cadence(
        args.emote_cadence or os.environ.get("ALDRICBOT_EMOTE_CADENCE"),
        IDLE_EMOTE_MIN_CYCLES, IDLE_EMOTE_MAX_CYCLES,
    )
    proactive_min_cycles, proactive_max_cycles = _parse_cadence(
        args.proactive_cadence or os.environ.get("ALDRICBOT_PROACTIVE_CADENCE"),
        PROACTIVE_MIN_CYCLES, PROACTIVE_MAX_CYCLES,
    )

    _log(f"Starting AldricBot daemon (PID {os.getpid()})")
    _log(f"Character: {args.character}")
    _log(f"Backend: {args.backend}")
    if args.backend in ("claude", "anthropic"):
        _log(f"Model: {args.model or 'haiku'}")
    else:
        _log(f"OpenAI-compatible URL: {args.llm_url}")
        _log(f"OpenAI-compatible model: {args.llm_model}")
    _log(f"Session TTL: {args.session_ttl}h")
    _log(f"Admin: {args.admin or '(none — admin commands disabled)'}")
    _log(f"Idle emotes: {'enabled' if idle_emotes_enabled else 'disabled'}"
         f" (cadence: {emote_min_cycles * CYCLE_SECONDS // 60}-{emote_max_cycles * CYCLE_SECONDS // 60} min)")
    _log(f"Proactive RP: {'enabled' if proactive_rp_enabled else 'disabled'}"
         f" (cadence: {proactive_min_cycles * CYCLE_SECONDS // 60}-{proactive_max_cycles * CYCLE_SECONDS // 60} min)")
    _log(f"Lock file: {DAEMON_LOCK}")

    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)

    setup()

    # Initialize event dispatcher
    dispatcher = EventDispatcher()
    dispatcher.register(ChatHandler())
    dispatcher.register(LoginHandler())
    dispatcher.register(AchievementHandler())
    dispatcher.register(LevelUpHandler())
    dispatcher.register(TradeHandler())
    dispatcher.load_timestamps()

    # Build the configured LLM backend.
    from aldricbot.llm.factory import get_backend as _get_backend
    backend = _get_backend(
        backend_name=args.backend,
        state_dir=STATE_DIR,
        persona_prompt_path=PERSONA_PROMPT_PATH,
        persona_text=persona_text,
        claude_model=args.model,
        session_ttl_hours=args.session_ttl,
        llm_url=args.llm_url,
        llm_model=args.llm_model,
        llm_ctx_size=args.llm_ctx_size,
        llm_max_history_pairs=args.llm_max_history_pairs,
        anthropic_api_key=_anthropic_api_key(),
        llm_api_key=os.environ.get("ALDRICBOT_LLM_API_KEY"),
    )

    cycle = 0
    next_emote_cycle = _random_emote_delay(emote_min_cycles, emote_max_cycles)
    next_proactive_cycle = _load_proactive_cycle(0, proactive_min_cycles, proactive_max_cycles)
    auth_ok = True
    next_auth_check = AUTH_CHECK_INTERVAL
    next_keepalive = AUTH_KEEPALIVE_INTERVAL

    # Verify auth at startup
    if check_auth(backend):
        _log("Auth verified: backend healthy")
    else:
        _log("WARNING: Auth/health check failed at startup — backend calls will be skipped")
        _log(_auth_hint(args.backend, args.llm_url))
        auth_ok = False

    prev_gold = None
    try:
        while True:
            if shutdown_requested:
                _log("Shutdown requested — sending farewell")
                try:
                    input_control.send_chat_command(farewell_emote)
                except Exception as e:
                    _log(f"Error sending farewell emote: {e}")
                break

            hs = memory.load_hide_and_seek()
            hs_active = hs.get("active", False)

            send_reload()
            time.sleep(CYCLE_SECONDS)

            state = read_game_state()
            cycle += 1

            # Gold tracking for H&S fallback detection
            current_gold = state.get("playerGold")
            if hs_active:
                _log(f"H&S cycle {cycle}: tradeCompletedWith={state.get('tradeCompletedWith')!r}, "
                     f"tradePartnerName={state.get('tradePartnerName')!r}, "
                     f"playerGold={current_gold}, prev_gold={prev_gold}")

            # Periodic auth/health check
            if cycle >= next_auth_check:
                was_ok = auth_ok
                auth_ok = check_auth(backend)
                next_auth_check = cycle + AUTH_CHECK_INTERVAL
                if auth_ok and not was_ok:
                    _log("Backend restored — resuming calls")
                elif not auth_ok and was_ok:
                    _log("WARNING: Backend unhealthy — pausing calls")
                    _log(_auth_hint(args.backend, args.llm_url))

            # Periodic keepalive — only relevant for backends that need it (Claude OAuth).
            if (
                proactive_rp_enabled
                and auth_ok
                and getattr(backend, "needs_keepalive", False)
                and cycle >= next_keepalive
            ):
                if not auth_keepalive(backend):
                    auth_ok = False
                    _log("WARNING: Keepalive failed — pausing backend calls")
                    _log(_auth_hint(args.backend, args.llm_url))
                next_keepalive = cycle + AUTH_KEEPALIVE_INTERVAL

            # Check persistent trade-completed flag (primary detection path)
            trade_completed_with = state.get("tradeCompletedWith")
            if trade_completed_with and hs_active:
                complete_hide_and_seek_trade(trade_completed_with)
                hs_active = False  # prevent duplicate processing this cycle

            # Gold-based fallback: detect trade completion via gold change
            # Aldric pays the reward; the finder may also give gold (tip/gift),
            # so net change can be less than expected, zero, or even positive.
            # Any non-zero gold change + known trade partner = completed trade.
            if hs_active and prev_gold is not None and current_gold is not None:
                trade_partner = state.get("tradePartnerName")
                if trade_partner and prev_gold != current_gold:
                    expected_copper = hs.get("current_reward_copper", hs.get("reward_copper", 0))
                    gold_change = current_gold - prev_gold
                    _log(f"H&S gold fallback triggered: gold changed by {gold_change:+d} "
                         f"(expected -{expected_copper}), partner: {trade_partner}")
                    complete_hide_and_seek_trade(trade_partner)
                    hs_active = False

            prev_gold = current_gold

            # Extract zone info for prompts
            player = state.get("player", {})
            zone = player.get("zone", "")
            sub_zone = player.get("subZone", "")

            # Compute calendar context for this cycle
            calendar_context = calendar.get_calendar_context(datetime.now().date())

            # Dispatch all messages and events to handlers
            ctx = EventContext(
                zone=zone,
                sub_zone=sub_zone,
                model=args.model,
                session_ttl=args.session_ttl,
                auth_ok=auth_ok,
                cycle=cycle,
                admin_name=args.admin,
                calendar_context=calendar_context,
                character_name=args.character,
                persona=persona,
                backend=backend,
                backend_kind=args.backend,
            )
            auth_ok, had_messages = dispatcher.dispatch(state, ctx)

            if not auth_ok and ctx.auth_ok != auth_ok:
                _log("WARNING: Auth expired — pausing backend calls")
                _log(_auth_hint(args.backend, args.llm_url))

            if had_messages:
                # Reset idle/proactive timers — activity just happened
                next_emote_cycle = cycle + _random_emote_delay(emote_min_cycles, emote_max_cycles)
                next_proactive_cycle = cycle + _random_proactive_delay(proactive_min_cycles, proactive_max_cycles)
                _save_proactive_cycle(next_proactive_cycle)

            # Idle emotes when no messages for a while
            if idle_emotes_enabled and not had_messages and cycle >= next_emote_cycle:
                # Blend seasonal emotes into the pool
                emote_pool = list(idle_emotes)
                season_name = calendar.get_season(datetime.now().date())["name"]
                emote_pool.extend(seasonal_emotes.get(season_name, []))
                for event in calendar.get_active_events(datetime.now().date()):
                    emote_pool.extend(seasonal_emotes.get(event["name"], []))
                emote = random.choice(emote_pool)
                _log(f"Idle emote: {emote}")
                try:
                    input_control.send_chat_command(emote)
                except Exception as e:
                    _log(f"Error sending idle emote: {e}")
                next_emote_cycle = cycle + _random_emote_delay(emote_min_cycles, emote_max_cycles)

            # Proactive RP when idle for a long time
            if proactive_rp_enabled and not had_messages and cycle >= next_proactive_cycle:
                if auth_ok:
                    _log(f"Proactive RP triggered (cycle {cycle})")
                    ok = invoke_claude_proactive(
                        zone=zone,
                        sub_zone=sub_zone,
                        model=args.model,
                        session_ttl=args.session_ttl,
                        backend=backend,
                    )
                    if not ok:
                        auth_ok = False
                        _log("WARNING: Auth expired — pausing backend calls")
                        _log(_auth_hint(args.backend, args.llm_url))
                next_emote_cycle = cycle + _random_emote_delay(emote_min_cycles, emote_max_cycles)
                next_proactive_cycle = cycle + _random_proactive_delay(proactive_min_cycles, proactive_max_cycles)
                _save_proactive_cycle(next_proactive_cycle)

            # Anti-AFK sit/stand periodically
            if not had_messages and cycle % AFK_SIT_EVERY == 0:
                _log(f"AFK sit/stand (cycle {cycle})")
                do_afk_sit()

            # Hide-and-seek trade setup — after processing, before next /reload
            hs = memory.load_hide_and_seek()
            if hs.get("active", False):
                copper = hs.get("current_reward_copper", hs.get("reward_copper", 0))
                _log(f"H&S trade: SetTradeMoney({copper}), clicking TradeFrameTradeButton")
                input_control.send_chat_command(f"/script SetTradeMoney({copper})")
                time.sleep(1)
                input_control.send_chat_command("/click TradeFrameTradeButton")
                time.sleep(2)
    except KeyboardInterrupt:
        _log("Interrupted by user (KeyboardInterrupt)")
    except Exception as e:
        _log(f"Fatal error: {e}")
        sys.exit(1)
    finally:
        teardown()
        _log("Daemon stopped")


if __name__ == "__main__":
    main()
