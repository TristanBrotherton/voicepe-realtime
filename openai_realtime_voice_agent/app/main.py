"""Main application entry point using Pipecat."""
import os
import sys
import asyncio
import dataclasses
import logging
from typing import Optional
import dotenv
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.services.openai.realtime.llm import OpenAIRealtimeLLMService
from app.background import spawn
from app.mcp_service import HomeAssistantMCPService
from app.phase_emitter import TurnLiveness
from app.disconnect_tool import get_disconnect_tool_definition, create_disconnect_tool_handler
from app.web_search_tool import get_web_search_tool_definition, create_web_search_tool_handler
from app.audio_recording_service import AudioRecordingService
from app.session_manager import SessionManager
from app.websocket_handler import WebSocketHandler
from app.speaker_context import SpeakerProbe
from app.timers import TimerRegistry, get_timer_tool_definitions, register_timer_tools
from app.announce_http import start_announce_server
from app.live_tasks import deliver_external_result
from app.openclaw_tool import (
    get_openclaw_tool_definition,
    send_task_message,
    get_recall_tool_definition,
    get_text_delivery_tool_definition,
    discussions_enabled,
    get_discussion_tool_definitions,
    register_discussion_tools,
    openclaw_url,
    register_openclaw_tool,
)
from app.voice_memory import (
    memory_instructions,
    get_memory_tool_definitions,
    register_memory_tools,
)
from app.realtime_payload import transform_gpt_transcription_language
from app.realtime_observer import ObservedSocket
from app.action_gate import (
    ActionGate,
    EntityDirectory,
    get_confirm_tool_definition,
    replace_arguments,
)
from app.tool_guards import GuardedToolsMixin
from app.live_cost import USD_PER_SESSION_MINUTE
from app.voice_runtime import (
    LIVE,
    LiveConfig,
    check_live_deployable,
    live_voice_for,
    parity_report_lines,
    resolve_output_lead_ms,
    resolve_voice_runtime,
)
from app.device_auth import DeviceAuth
from app.device_config import DeviceDirectory, tool_denied
from app.spoken_prompts import (
    DEFAULT_SILENT_ACK_TOOLS,
    DEFAULT_SLOW_TOOLS,
    SpokenPrompts,
    TTSCache,
    classify_error,
    pick_voice,
)
from app.wake_events import CaptureConfig, WakeEventStore
from app.turn_admission import turn_admission_instructions
from app.enrollment import (
    EnrollmentRecorder,
    EnrollmentConductor,
    get_enrollment_tool_definition,
    create_enrollment_tool_handler,
    get_false_alarm_tool_definition,
    create_false_alarm_tool_handler,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Reduce verbosity of noisy loggers
logging.getLogger("aiortc").setLevel(logging.WARNING)
logging.getLogger("websockets").setLevel(logging.WARNING)
logging.getLogger("__main__").setLevel(logging.INFO)


def _resolve_choice(env_var: str, custom_env_var: str, default: str) -> str:
    """Resolve a dropdown option that supports a 'custom' escape hatch.

    The add-on UI renders these as a `list(...|custom)` dropdown plus a sibling
    free-text *_custom field. When the dropdown is set to "custom", use the
    custom field's value; otherwise use the dropdown value. Falls back to
    `default` if the resolved value is empty (e.g. "custom" picked but the custom
    field left blank).
    """
    choice = os.environ.get(env_var, default).strip()
    if choice.lower() == "custom":
        custom = os.environ.get(custom_env_var, "").strip()
        if custom:
            return custom
        logger.warning(
            f"⚠️ {env_var}=custom but {custom_env_var} is empty; falling back to {default!r}"
        )
        return default
    return choice or default

dotenv.load_dotenv()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    return default


def _env_list(name: str, default: str = "") -> list:
    return [t.strip() for t in os.environ.get(name, default).split(",") if t.strip()]


TOOL_ACK_INSTRUCTIONS = """

TOOL USE: Call tools without announcing them — never say "let me check" or
"one moment" before or while a tool runs. When a lookup is slow, the device
plays a short acknowledgement by itself. Speak once, with the result.
"""

CONFIRMATION_INSTRUCTIONS = """

CONFIRMATIONS: Some actions (unlocking, opening garages or gates, alarm
changes) return "confirmation_required" instead of running. Then ask one short
yes/no question and call confirm_action only after the user clearly says yes.
"""

# GPT-Live splits the prompt (per the official migration guide): conversation
# style and the delegation policy stay with the voice model; tool procedures
# move to the delegated Responses backend.
LIVE_DELEGATION_POLICY = """

Delegation policy:
Backend tools:
{capabilities}

Delegate to the backend when:
- The request needs any backend tool, a lookup, or careful reasoning.
- A correction changes work already requested.

Do not delegate to the backend when:
- You can answer from the conversation or a still-current result.
- You need a brief clarification to understand the request.

Delegate before giving an answer that depends on backend work. Do not guess
the result while waiting, and do not announce that you are delegating. Report
an action as done only after the backend confirms it.

Current time and date require a fresh backend lookup for every request; never
answer from a prior clock result or from your own estimate.

Smart-home actions and state are backend-only. You cannot control or observe
the home directly. Every request to read or change a device, entity, area,
scene, list, or other Home Assistant state MUST be delegated before you answer.
Clear household imperatives are addressed requests even when the user does not
say your name. In particular, "add X to the shopping list", list edits, timer
commands, and requests to turn, set, lock, open, play, or stop something are
never accidental-wake fragments: delegate them immediately.
Never say "done", "of course", or otherwise imply success unless the backend
returned a completed result for that request in this turn. If you have not
delegated, ask one brief clarification when needed; otherwise say the action
could not be completed. Do not simulate a successful tool result.

Interruption policy: Stop speaking when the user interrupts. Listen to what
they say.
"""

# Router mode (0.18.26): the voice has no tools and is never the one that
# decides whether work happens. It acknowledges, then says verified results.
# There is no instruction to stay silent and no ban on acknowledging.
LIVE_ROUTER_POLICY = """

How this assistant works:
{capabilities}
You have no tools of your own. A separate system carries out every home request (devices, lists, timers, memory, messages, searches, the clock) as soon as the user finishes speaking, and then gives you the verified result to say. Earlier style notes about calling tools silently do not apply to you.
- When a request needs the home or a lookup, or anything you cannot answer from this conversation, acknowledge it at once in two to four words, for example "One moment.", "Let me check." or "Sure, one sec." Then wait for the result, and say it briefly in your own words. Do not guess the result while waiting.
- Never say an action is done, and never state a device state, list item, the time, or a looked-up fact, until the result arrives. If the result says something failed or needs a yes first, say exactly that.
- Answer greetings, small talk and general knowledge yourself, briefly.

Interruption policy: Stop speaking when the user interrupts. Listen to what they say.
"""

LIVE_BACKEND_DEFAULT_INSTRUCTIONS = """## Voice conversation context
You are the backend of a smart-home voice assistant in a live spoken
conversation. Transcripts can contain mistakes, unfinished phrases, and later
corrections. Use the latest context. If a needed detail is unclear, return a
short question for the assistant to ask instead of guessing.

## Task instructions
Carry out requests with the available tools immediately; never claim an
action succeeded unless its tool result confirms it. Use ordinary device
names, never entity IDs. Call one tool at a time.
"""

LIVE_BACKEND_CONFIRMATION_INSTRUCTIONS = """
Some actions (unlocking, opening garages or gates, alarm changes) return
"confirmation_required" instead of running. Return a short yes/no question for
the assistant to ask, and call confirm_action with the given confirm_id only
after the user has clearly said yes in a later request.
"""

LIVE_BACKEND_RESULT_INSTRUCTIONS = """
## Return the result
Return the relevant facts, the task's current status, and the next step in
one or two short sentences suitable for speech. No URLs, lists, or markdown.
"""


def is_openclaw_mcp_duplicate(name: str) -> bool:
    """True when an MCP namespace exposes the native agent tool again."""
    return (name or "").rsplit("__", 1)[-1] == "ask_openclaw"


def live_conversation_instructions(shared_instructions: str, tools: list) -> str:
    """The GPT-Live session prompt: the shared prompt plus the delegation policy."""
    return shared_instructions + LIVE_DELEGATION_POLICY.format(capabilities=_capability_lines(tools))


def local_time_stamp(now=None) -> str:
    """The local date and time as the voice should hear it."""
    from datetime import datetime
    now = now or datetime.now().astimezone()
    hour = now.strftime("%I").lstrip("0") or "12"
    return f"{now.strftime('%A, %B')} {now.day}, {now.year}, {hour}:{now.strftime('%M %p')}"


def live_router_instructions(shared_instructions: str, tools: list, now=None) -> str:
    """The GPT-Live session prompt in router mode, built at every session start.

    Stable text first; the date and time (the only part that changes between
    wakes) last.
    """
    return (shared_instructions + LIVE_ROUTER_POLICY.format(capabilities=_capability_lines(tools))
            + f"\nCurrent local date and time when this conversation started: {local_time_stamp(now)}.")


def router_context(now=None) -> str:
    """Volatile context for the router's backend: last in its input."""
    return f"Current local date and time: {local_time_stamp(now)}." + memory_instructions()


def _capability_lines(tools: list) -> str:
    names = [t.get("name", "") for t in tools if t.get("name")]
    groups = []
    if any(n.startswith(("Hass", "intent__", "mcp__")) or n in ("get_live_context", "GetLiveContext") for n in names):
        groups.append("- Smart home: read and control Home Assistant devices, lists, and scenes.")
    if "web_search" in names:
        groups.append("- Web search: current information such as weather, news, and facts.")
    if {"set_timer", "cancel_timer", "list_timers"} & set(names):
        groups.append("- Timers: set, cancel, and list countdown timers.")
    if {"remember", "forget", "list_memories"} & set(names):
        groups.append("- Memory: remember, forget, and list standing household notes.")
    if {"ask_openclaw", "recall_memory"} & set(names):
        groups.append("- Personal assistant: calendars, messages, calls, research, and long-term recall.")
    if "voice_enrollment" in names:
        groups.append("- Voice enrollment and false-wake marking.")
    if "confirm_action" in names:
        groups.append("- Confirmation of consequential actions after the user says yes.")
    others = [n for n in names if not n.startswith(("Hass", "intent__", "mcp__")) and n not in (
        "web_search", "set_timer", "cancel_timer", "list_timers", "remember", "forget",
        "list_memories", "ask_openclaw", "recall_memory", "voice_enrollment", "mark_false_wake",
        "confirm_action", "disconnect_client", "get_live_context", "GetLiveContext")]
    if others:
        groups.append("- Other tools: " + ", ".join(sorted(others)[:20]) + ".")
    if not groups:
        groups.append("- (no backend tools are configured)")
    return "\n".join(groups)


def live_backend_instructions(
    custom: str, confirmations: bool, trusted_context: str = ""
) -> str:
    """The delegated Responses backend prompt (operator override or the default)."""
    base = custom.strip() if custom and custom.strip() else LIVE_BACKEND_DEFAULT_INSTRUCTIONS
    if trusted_context.strip():
        # The Live frontend's session instructions are not the delegated
        # Responses backend's instructions. Preserve operator policy and
        # current household memory explicitly instead of assuming delegation
        # will copy them across that boundary.
        base += "\n\n## Trusted assistant context\n" + trusted_context.strip()
    if confirmations:
        base += LIVE_BACKEND_CONFIRMATION_INSTRUCTIONS
    return base + LIVE_BACKEND_RESULT_INSTRUCTIONS


class SafeRealtimeLLMService(GuardedToolsMixin, OpenAIRealtimeLLMService):
    """OpenAIRealtimeLLMService with audio-truncation-on-interruption disabled.

    pipecat's `_truncate_current_audio_response()` (called by `_handle_interruption`
    on EVERY interruption — both our device "stop" AND pipecat's own server-VAD
    barge-in when the user wakes/speaks mid-reply) sends a
    `conversation.item.truncate` with `audio_end_ms = wall-clock ms since audio
    start`. But OpenAI BURSTS the reply faster than real-time, so that elapsed
    value massively overshoots the audio that actually exists, and OpenAI rejects
    it with `invalid_request_error("Audio content of N ms is already shorter than
    M ms")`. That errored truncate wedges the realtime session, so the user's very
    next turn gets NO response — the recurring "interrupt, then immediately ask
    again → silence" bug (confirmed in logs: session goes quiet right after
    `_truncate_current_audio_response`).

    The device stops playback authoritatively on its own, so server-side
    truncation buys us nothing. No-op it. (Cost: OpenAI's conversation history
    keeps the full assistant text the user may not have fully heard — purely
    cosmetic for context.)
    """

    async def _truncate_current_audio_response(self):  # type: ignore[override]
        return

    async def send_client_event(self, event):  # type: ignore[override]
        """Serialize GPT transcription models with their required `languages` field.

        Pipecat 0.0.97 only exposes the legacy singular `language` field on
        InputAudioTranscription. OpenAI rejects that field for newer GPT
        transcription models, which instead expect `languages: [<ISO code>]`.
        """
        payload = event.model_dump(exclude_none=True)
        transform_gpt_transcription_language(payload)
        await self._ws_send(payload)

    # Per-response cost accounting (fork). The API reports exact token usage in
    # every response.done; pipecat only pushes it as metrics frames. Log the
    # breakdown + estimated $ (measured 2026-07-12: warm turn ≈ $0.003-0.013,
    # cold session-first turn ≈ $0.019 — the 4.4k-token instruction+tool prefix
    # uncached) and publish a daily cost sensor to HA.
    _RATES = (  # $/1M tokens: (text_in, text_out, audio_in, audio_out, cached)
        (0.60, 2.40, 10.0, 20.0, 0.06)
        if "mini" in (os.environ.get("OPENAI_MODEL_CUSTOM") or os.environ.get("OPENAI_MODEL") or "")
        else (4.0, 24.0, 32.0, 64.0, 0.40)
    )

    async def _handle_evt_response_done(self, evt):  # type: ignore[override]
        try:
            u = evt.response.usage
            itd = getattr(u, "input_token_details", None)
            otd = getattr(u, "output_token_details", None)
            ctd = getattr(itd, "cached_tokens_details", None)
            in_text = getattr(itd, "text_tokens", 0) or 0
            in_audio = getattr(itd, "audio_tokens", 0) or 0
            cached = getattr(itd, "cached_tokens", 0) or 0
            c_text = getattr(ctd, "text_tokens", 0) or 0
            c_audio = getattr(ctd, "audio_tokens", 0) or 0
            out_text = getattr(otd, "text_tokens", 0) or 0
            out_audio = getattr(otd, "audio_tokens", 0) or 0
            ti, to, ai, ao, ca = self._RATES
            cost = (max(0, in_text - c_text) * ti + max(0, in_audio - c_audio) * ai
                    + cached * ca + out_text * to + out_audio * ao) / 1e6
            logger.info(
                f"💰 usage: in {in_text}txt+{in_audio}aud (cached {cached}) "
                f"out {out_text}txt+{out_audio}aud ≈ ${cost:.4f}"
            )
            from .ha_sensors import PUBLISHER
            spawn(PUBLISHER.usage(cost, {
                "in_text": in_text, "in_audio": in_audio, "cached": cached,
                "out_text": out_text, "out_audio": out_audio}), "usage-publish")
        except Exception as e:
            logger.debug(f"usage accounting failed: {e!r}")
        silent = self._is_silent_response(evt)
        await super()._handle_evt_response_done(evt)
        if silent:
            callback = getattr(self, "on_silent_response", None)
            if callback is not None:
                try:
                    callback()
                except Exception as e:
                    logger.debug(f"silent-response observer failed: {e!r}")

    def _is_silent_response(self, evt) -> bool:
        """A completed response with no audio and no tool call.

        That is the turn-admission policy declining an accidental wake: no Bot
        frames will follow, so the phase machine must close the turn itself.
        """
        response = getattr(evt, "response", None)
        if response is None or getattr(response, "status", None) != "completed":
            return False
        if getattr(response, "id", None) in getattr(self, "_responses_with_audio", set()):
            return False
        for item in getattr(response, "output", None) or []:
            if getattr(item, "type", None) == "function_call":
                return False
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", None) in ("output_audio", "audio"):
                    return False
        return True

    # -- per-turn timeline stamps (app/turn_timeline.py) -----------------------
    def _timeline(self):
        return getattr(self, "turn_timeline", None)

    async def _send_user_audio(self, frame):  # type: ignore[override]
        # Session-relative input audio clock: OpenAI's audio_end_ms is measured
        # on the same axis, so (appended - audio_end_ms) is the audio streamed
        # after the real end of speech before the VAD declared end-of-turn.
        self._appended_audio_ms = getattr(self, "_appended_audio_ms", 0.0) + len(frame.audio) / 48.0
        await super()._send_user_audio(frame)

    async def _handle_evt_speech_started(self, evt):  # type: ignore[override]
        timeline = self._timeline()
        if timeline is not None:
            turn = timeline.ensure_active()
            timeline.mark("speech_started")
            self._speech_audio_start_ms = getattr(evt, "audio_start_ms", None)
            turn.meta.setdefault("model_name", getattr(self, "model_name", ""))
        await super()._handle_evt_speech_started(evt)

    async def _handle_evt_speech_stopped(self, evt):  # type: ignore[override]
        timeline = self._timeline()
        if timeline is not None:
            timeline.note_speech_stopped(
                getattr(evt, "audio_end_ms", None),
                getattr(self, "_speech_audio_start_ms", None),
                getattr(self, "_appended_audio_ms", None),
            )
        await super()._handle_evt_speech_stopped(evt)

    async def _handle_evt_audio_delta(self, evt):  # type: ignore[override]
        responses = getattr(self, "_responses_with_audio", None)
        if responses is None:
            responses = self._responses_with_audio = set()
        response_id = getattr(evt, "response_id", None)
        if response_id not in responses:
            responses.add(response_id)
            if len(responses) > 64:
                responses.clear()
                responses.add(response_id)
            timeline = self._timeline()
            if timeline is not None:
                timeline.mark("first_model_audio")
            callback = getattr(self, "on_response_audio", None)
            if callback is not None:
                try:
                    callback()
                except Exception as e:
                    logger.debug(f"response-audio observer failed: {e!r}")
        await super()._handle_evt_audio_delta(evt)

    def _observe_server_event(self, event_type: str, _message) -> None:
        if event_type == "response.created":
            timeline = self._timeline()
            if timeline is not None:
                timeline.mark("response_created")

    async def reset_conversation(self):  # type: ignore[override]
        """Reconnect WITHOUT forcing a response on the reconnected session.

        pipecat's reset_conversation() (used by ConnectionRecovery on a 60-min cap
        / keepalive drop) reconnects and leaves `_llm_needs_conversation_setup =
        True`. The collision: if a turn was mid-flight when the WS dropped,
        `_create_response()` had already set `_run_llm_when_api_session_ready =
        True` (because `_api_session_ready` went False on disconnect). After the
        reconnect, the `session.updated` handler sees that flag and fires
        `_create_response()` — but under semantic_vad (`create_response=true`) the
        SERVER also auto-creates a response for the user's next turn. Two
        response.create events collide → `conversation_already_has_active_response`,
        and that turn gets no answer (observed: first turn right after a reconnect
        fails, ~1 in 20 reconnects — whenever the user happens to speak in the few
        seconds just after a reconnect).

        Fix: after the normal reconnect, clear `_run_llm_when_api_session_ready` so
        the reconnected session does NOT self-create a response, and set
        `_llm_needs_conversation_setup = False` (same as the startup pre-seed) — the
        server-VAD drives every user-turn response, so we never need to create one
        ourselves on reconnect. The live context is untouched (it's restored by the
        SessionManager on the next real turn).
        """
        # A replacement Realtime conversation does not contain the function
        # calls from the old socket. Pipecat keeps their results in the shared
        # LLM context, though, and clears its own sent-result bookkeeping on
        # reconnect. Without preserving those IDs, the next tool completion
        # replays an old function_call_output into the new conversation. OpenAI
        # rejects it with invalid_tool_call_id after the requested action has
        # already succeeded, leaving the user with no spoken acknowledgement.
        old_tool_call_ids = set()
        context = getattr(self, "_context", None)
        if context is not None:
            try:
                old_tool_call_ids = {
                    message.get("tool_call_id")
                    for message in context.get_messages()
                    if isinstance(message, dict) and message.get("tool_call_id")
                }
            except Exception as e:  # pragma: no cover - defensive
                logger.warning(f"⚠️ could not snapshot tool-call history before reconnect: {e!r}")

        self._resetting_conversation = True
        self._appended_audio_ms = 0.0
        try:
            await super().reset_conversation()
            try:
                self._run_llm_when_api_session_ready = False
                self._llm_needs_conversation_setup = False
                self._completed_tool_calls.update(old_tool_call_ids)
            except Exception as e:  # pragma: no cover - defensive
                logger.warning(f"⚠️ could not clear post-reconnect response flags: {e!r}")
        finally:
            self._resetting_conversation = False

    # Error codes that must NOT kill the realtime session. pipecat 0.0.97's
    # _receive_task_handler does `_handle_evt_error(evt); return` on EVERY
    # error event — the reader task dies, the in-flight reply cuts off
    # mid-sentence and the session is deaf until the next connection death.
    # Observed live (2026-06-10): semantic_vad split one utterance into two
    # turns, the server's auto-created second response collided with the
    # first → conversation_already_has_active_response → the playing reply
    # stopped at 4.4 s and the session wedged. These codes are harmless
    # protocol races; the right move is to keep reading.
    BENIGN_ERROR_CODES = {
        # The server auto-created a response while one was still active
        # (VAD split a sentence into two turns). The active response keeps
        # streaming — nothing is broken.
        "conversation_already_has_active_response",
        # response.cancel landed after the response already finished (device
        # "stop" / the post-interrupt racing-response kill) — nothing to
        # cancel, nothing broken.
        "response_cancel_not_active",
        # input_audio_buffer.commit raced our input_audio_buffer.clear (device
        # "stop"): an empty commit is exactly the outcome we wanted.
        "input_audio_buffer_commit_empty",
    }

    async def _maybe_handle_evt_retrieve_conversation_item_error(self, evt):  # type: ignore[override]
        """Generic benign-error filter, hooked into pipecat's receive loop.

        pipecat's `_receive_task_handler` treats a True return from this
        method as "error handled — keep the receive loop alive"; every other
        error event kills the reader task (`_handle_evt_error` + `return`).
        It is the ONLY surviving path, so besides the original retrieve-item
        case (super()), we declare our benign protocol races handled here
        instead of letting them cut off live audio and wedge the session.
        """
        if await super()._maybe_handle_evt_retrieve_conversation_item_error(evt):
            return True
        code = getattr(getattr(evt, "error", None), "code", None)
        if code in self.BENIGN_ERROR_CODES:
            logger.warning(
                f"⚠️ benign realtime error ignored (session stays alive): {code}"
            )
            return True
        return False

    async def _receive_task_handler(self):  # type: ignore[override]
        """Surface OpenAI reader death as an ErrorFrame so recovery can act.

        pipecat's receive loop can end without producing ANY ErrorFrame: a
        silent server-side close ends the `async for` normally, and a network
        drop raises ConnectionClosed, which the task manager merely LOGS
        ("unexpected exception"). Nothing reaches ConnectionRecovery either
        way, so the session sat deaf for HOURS until the next user utterance
        hit the dead socket — losing that utterance (observed live twice).
        Wrap the loop and report its end; ConnectionRecovery treats the
        message as a reconnect trigger.
        """
        socket = getattr(self, "_websocket", None)
        if socket is not None and not isinstance(socket, ObservedSocket):
            from pipecat.services.openai.realtime import events as _rt_events
            self._websocket = ObservedSocket(
                socket,
                on_event=self._observe_server_event,
                known_types=getattr(_rt_events, "_server_event_types", None),
            )
        try:
            await super()._receive_task_handler()
        except asyncio.CancelledError:
            raise  # our own disconnect/reset tearing the task down — not a death
        except Exception as e:
            await self.push_error(error_msg=f"realtime receive loop died: {e!r}")
            return
        # reset_conversation() intentionally closes the old reader before
        # connecting the replacement session. That normal close is not a
        # recoverable failure and may arrive after the processor has stopped.
        if getattr(self, "_resetting_conversation", False):
            return
        # Loop ended without an exception: a clean server-side close, or the
        # fatal-error path (which already pushed its own ErrorFrame —
        # duplicates collapse in ConnectionRecovery's cooldown/guard).
        await self.push_error(error_msg="realtime receive loop ended — connection closed")


class Application:
    """Main application class using Pipecat."""
    
    def __init__(self):
        """Initialize application."""
        # NB: there is deliberately no application-wide pipeline, transport or
        # OpenAI service any more. Each connected device owns its own — see
        # WebSocketHandler.serve_connection — because sharing one of each is
        # what made a second device evict the first.
        self.websocket_handler: Optional[WebSocketHandler] = None
        self.mcp_service: Optional[HomeAssistantMCPService] = None
        self.audio_recording_service: Optional[AudioRecordingService] = None
        self.session_manager: Optional[SessionManager] = None
        self._pipeline_lock: Optional[asyncio.Lock] = None
        self.speaker_male_name = ""
        self.speaker_female_name = ""
        self.male_only_tools: set[str] = set()
        self.wake_events: Optional[WakeEventStore] = None
        self.device_auth: Optional[DeviceAuth] = None
        self.action_gate: Optional[ActionGate] = None
        self.spoken_prompts: Optional[SpokenPrompts] = None
        self._guest_state = {"value": False, "checked": -1e9}
        self.device_directory = DeviceDirectory()
        self.ha_intents = None
        
    async def initialize(self) -> None:
        """Initialize all components."""
        # Get configuration from environment
        openai_api_key = os.environ.get("OPENAI_API_KEY")
        websocket_port = int(os.environ.get("WEBSOCKET_PORT", "8080"))
        websocket_host = os.environ.get("WEBSOCKET_HOST", "0.0.0.0")
        
        # Get turn detection settings with defaults
        vad_threshold = float(os.environ.get("VAD_THRESHOLD", "0.5"))
        vad_prefix_padding_ms = int(os.environ.get("VAD_PREFIX_PADDING_MS", "300"))
        vad_silence_duration_ms = int(os.environ.get("VAD_SILENCE_DURATION_MS", "800"))

        # Turn detection mode. "semantic_vad" is OpenAI's recommended mode for
        # natural conversation: it detects a *semantic* end-of-utterance instead
        # of a fixed silence window, so it doesn't cut the user off on a pause
        # and is more resistant to speaker->mic echo. "server_vad" is the classic
        # silence-based detector tuned by the vad_* values above.
        turn_detection_type = os.environ.get("TURN_DETECTION_TYPE", "semantic_vad").strip().lower()
        if turn_detection_type not in ("semantic_vad", "server_vad"):
            logger.warning(f"⚠️ Unknown TURN_DETECTION_TYPE '{turn_detection_type}', falling back to semantic_vad")
            turn_detection_type = "semantic_vad"
        # semantic_vad eagerness: "low" waits longest before deciding the user is
        # done (fewest mid-sentence cut-offs). low | medium | high | auto.
        vad_eagerness = os.environ.get("VAD_EAGERNESS", "low").strip().lower()
        if vad_eagerness not in ("low", "medium", "high", "auto"):
            logger.warning(f"⚠️ Unknown VAD_EAGERNESS '{vad_eagerness}', falling back to low")
            vad_eagerness = "low"
        # Whether detected user speech may interrupt the assistant's reply
        # (handsfree barge-in). With imperfect device-side AEC, set this false so
        # speaker echo can't cut replies short; interrupt then only via the
        # device "stop" wake word / center button.
        interrupt_response = os.environ.get("INTERRUPT_RESPONSE", "false").strip().lower() == "true"
        # Who creates the OpenAI response each user turn (semantic_vad only).
        # TRUE (default) = the server creates a response on every detected
        # end-of-turn. This is REQUIRED for multi-turn: Pipecat 0.0.97's realtime
        # service only auto-creates a response for the FIRST context (turn 1) and
        # after tool results; plain 2nd/3rd user turns get NO response unless the
        # server makes it. FALSE reproduces the old single-turn-only behaviour
        # (turn 1 answers, turn 2 hangs in "thinking"). See create_openai_service.
        semantic_vad_create_response = os.environ.get("SEMANTIC_VAD_CREATE_RESPONSE", "true").strip().lower() == "true"
        # Expose the `disconnect_client` tool to the model. DEFAULT FALSE: on the
        # Voice PE the device owns its own session lifecycle (wake word starts a
        # turn, the no-speech watchdog / idle phase ends it), so a model-driven
        # disconnect just tears down the persistent WebSocket mid-conversation —
        # it was seen closing the socket DURING the first reply ("conversation_ended").
        # Only enable if your device relies on the backend to hang up.
        enable_disconnect_tool = os.environ.get("ENABLE_DISCONNECT_TOOL", "false").strip().lower() == "true"
        speaker_male_name = os.environ.get("SPEAKER_MALE_NAME", "").strip()
        speaker_female_name = os.environ.get("SPEAKER_FEMALE_NAME", "").strip()
        male_only_tools = {t.strip() for t in os.environ.get("MALE_ONLY_TOOLS", "").split(",") if t.strip()}
        # Pin the input-transcription language (ISO code, e.g. "nl"). Empty = let
        # the model auto-detect. Helps stop the model drifting to another
        # language; pair it with an explicit language lock in `instructions`.
        transcription_language = os.environ.get("TRANSCRIPTION_LANGUAGE", "").strip()
        # Model that transcribes the user's speech to TEXT (the transcript shown
        # in logs + put in the context). NOTE: this is NOT what gpt-realtime-2
        # uses to understand you — the main model hears the audio natively; this
        # only affects the side-channel transcript. Default "gpt-4o-transcribe".
        # Alternatives include "gpt-live-transcribe" (optimized for low-latency
        # live transcription) and "gpt-transcribe" (optimized for completed
        # audio). If the API rejects a value, transcription silently falls back;
        # check the logs.
        transcription_model = _resolve_choice(
            "TRANSCRIPTION_MODEL", "TRANSCRIPTION_MODEL_CUSTOM", "gpt-4o-transcribe"
        )

        # Get instructions with default
        instructions = os.environ.get("INSTRUCTIONS", "You are the Home Assistant Voice Agent and can control the Smart Home.")

        # OpenAI Realtime model + voice. These are dropdowns in the add-on UI with
        # a "custom" sentinel + a sibling *_CUSTOM free-text field; _resolve_choice
        # returns the custom value when the dropdown is "custom", else the dropdown.
        openai_model = _resolve_choice("OPENAI_MODEL", "OPENAI_MODEL_CUSTOM", "gpt-realtime-2")
        openai_voice = _resolve_choice("OPENAI_VOICE", "OPENAI_VOICE_CUSTOM", "marin")
        # Voice runtime (app/voice_runtime.py): "realtime" (the OpenAI Realtime
        # API, every install so far) or "live" (GPT-Live, a different protocol).
        # Unset = realtime, so existing installs are untouched by this option.
        voice_runtime = resolve_voice_runtime()

        # Playback speed (post-generation rate): 0.25-1.5, 1.0 = normal. Clamped.
        try:
            openai_speed = float(os.environ.get("OPENAI_SPEED", "1.0"))
        except (TypeError, ValueError):
            openai_speed = 1.0
        openai_speed = max(0.25, min(1.5, openai_speed))
        # Max reply length in output tokens. 0 = unlimited (API default). Caps a
        # runaway monologue + bounds per-response output-token cost.
        try:
            max_output_tokens = int(os.environ.get("MAX_OUTPUT_TOKENS", "0"))
        except (TypeError, ValueError):
            max_output_tokens = 0
        # Pass None when 0/unset so SessionProperties omits it (API default "inf").
        max_output_tokens = max_output_tokens if max_output_tokens > 0 else None
        live_config = None
        if voice_runtime == LIVE:
            live_config = LiveConfig.from_env(
                configured_voice=openai_voice, max_output_tokens=max_output_tokens
            )
            logger.info(
                f"🟢 voice runtime: GPT-Live (model={live_config.model}, "
                f"backend={live_config.backend_model}, reasoning={live_config.reasoning_effort}, "
                f"voice={live_config.voice or 'server default'})"
            )
            for line in parity_report_lines():
                logger.info(f"   parity · {line}")
            if live_config.ignored:
                logger.warning(f"⚠️ options without a GPT-Live equivalent are ignored: {live_config.ignored}")
            # Unsupported parity items block the Live runtime until acknowledged.
            check_live_deployable(live_config)
        else:
            logger.info(f"🎙️ voice runtime: OpenAI Realtime (model={openai_model})")
        # Input noise reduction: "near_field" | "far_field" | "" (off). Anything
        # else is treated as off so a typo can't reach the API.
        noise_reduction = os.environ.get("NOISE_REDUCTION", "").strip().lower()
        if noise_reduction not in ("near_field", "far_field"):
            noise_reduction = ""

        # Optional allow-list to trim the (large) ha-mcp tool set exposed to the
        # model. Comma-separated tool names; empty means expose all.
        mcp_tool_allowlist = [t.strip() for t in os.environ.get("MCP_TOOL_ALLOWLIST", "").split(",") if t.strip()]
        
        # Web search: let the assistant look things up online (weather, news,
        # facts). ON by default; existing installs keep their saved option, so an
        # Update won't silently flip it. When on, a `web_search` function tool
        # calls OpenAI's Responses web_search built-in tool server-side (using
        # OPENAI_API_KEY) and returns a short spoken answer. The model is
        # configurable so a different price/quality — or a renamed model — needs
        # no code change.
        enable_web_search = os.environ.get("ENABLE_WEB_SEARCH", "true").lower() == "true"
        web_search_model = _resolve_choice(
            "WEB_SEARCH_MODEL", "WEB_SEARCH_MODEL_CUSTOM", "gpt-5.5"
        )

        # Get recording setting (optional, defaults to false)
        enable_recording = os.environ.get("ENABLE_RECORDING", "false").lower() == "true"
        
        # Post-reply follow-up window: how many seconds the device keeps the mic
        # open after the assistant finishes so the user can answer back without
        # re-saying the wake word. Sent to the device in the `hello` handshake as
        # follow_up_ms; the device opens the mic (after its TTS tail drains) and
        # shows the listening LED for that long. 0 disables (turn-based).
        try:
            follow_up_listen_seconds = int(os.environ.get("FOLLOW_UP_LISTEN_SECONDS", "8"))
        except (TypeError, ValueError):
            follow_up_listen_seconds = 8
        follow_up_listen_seconds = max(0, min(60, follow_up_listen_seconds))
        follow_up_ms = follow_up_listen_seconds * 1000
        # Hold that window open while the user is still talking
        # (app/followup_hold.py): the add-on hears speech begin and tells the
        # device before its timer fires; GPT-Live's transcript cannot, it
        # comes only when the utterance ends.
        follow_up_hold = _env_bool("FOLLOW_UP_HOLD_ON_SPEECH", True)
        # Delay (ms) before the follow-up mic opens, bridging the device speaker's
        # hardware tail so the mic doesn't catch the reply's own end. Sent to the
        # device in `hello`; lower = snappier, higher = safer against echo.
        try:
            follow_up_open_delay_ms = int(os.environ.get("FOLLOW_UP_OPEN_DELAY_MS", "700"))
        except (TypeError, ValueError):
            follow_up_open_delay_ms = 700
        follow_up_open_delay_ms = max(0, min(5000, follow_up_open_delay_ms))
        # Same idea at the WAKE boundary: delay (ms) after the wake chime before
        # the mic opens, so the chime's own hardware tail doesn't leak into the
        # fresh mic and become a ghost turn (the wake-path twin of
        # follow_up_open_delay_ms — the yaml wake handler reads it via a lambda).
        try:
            wake_open_delay_ms = int(os.environ.get("WAKE_OPEN_DELAY_MS", "700"))
        except (TypeError, ValueError):
            wake_open_delay_ms = 700
        wake_open_delay_ms = max(0, min(5000, wake_open_delay_ms))
        # Playback jitter buffer (ms): the device holds incoming TTS until this
        # much has accumulated before playing, so a brief network hiccup doesn't
        # dry out the speaker chain mid-word (audible crackle). Sent in `hello`.
        try:
            playback_prebuffer_ms = int(os.environ.get("PLAYBACK_PREBUFFER_MS", "150"))
        except (TypeError, ValueError):
            playback_prebuffer_ms = 150
        playback_prebuffer_ms = max(0, min(2000, playback_prebuffer_ms))
        # Relay-side output lead buffer (ms): hold the first LEAD_MS of each
        # reply and burst it to prime the device against the resampler
        # cold-start (app/output_lead_buffer.py).
        #
        # Realtime: 0 = disabled, opt-in until runtime-validated per install.
        #
        # GPT-Live: not used. The speaker owner sends reply audio as soon as
        # it exists and the device's cold-start prime is the only start
        # latency (docs/device-protocol.md).
        output_lead_buffer_ms = resolve_output_lead_ms(os.environ.get("OUTPUT_LEAD_BUFFER_MS"))
        if voice_runtime == LIVE and output_lead_buffer_ms > 0:
            logger.info("ℹ️ output_lead_buffer_ms is ignored with voice_runtime=live: "
                        "the speaker owner sets the pace (chain_prime_ms tunes the device's start)")

        # Get session reuse timeout and initialize session manager
        session_reuse_timeout = float(os.environ.get("SESSION_REUSE_TIMEOUT_SECONDS", "300"))
        # Cap on restored conversation history (0 = unlimited). Bounds per-turn
        # tokens so a long chat doesn't trip OpenAI's TPM rate limit (gpt-realtime
        # re-bills the whole conversation on every response; pipecat has no
        # truncation). Default 12 keeps recent continuity cheaply.
        try:
            max_context_messages = int(os.environ.get("MAX_CONTEXT_MESSAGES", "12"))
        except (TypeError, ValueError):
            max_context_messages = 12
        max_context_messages = max(0, max_context_messages)
        self.session_manager = SessionManager(
            reuse_timeout=session_reuse_timeout,
            max_restored_messages=max_context_messages,
        )
        logger.info(
            f"Session reuse timeout: {session_reuse_timeout} seconds, "
            f"max restored messages: {max_context_messages or 'unlimited'}"
        )
        
        if not openai_api_key:
            raise ValueError("OPENAI_API_KEY environment variable is required")
        
        # Initialize Home Assistant MCP Service
        mcp_client = None
        try:
            supervisor_token = os.environ.get("LONGLIVED_TOKEN") or os.environ.get("SUPERVISOR_TOKEN")
            ha_mcp_url = os.environ.get("HA_MCP_URL", "http://supervisor/core/api/mcp")
            if supervisor_token:
                logger.info("Loading Home Assistant MCP tools...")
                self.mcp_service = HomeAssistantMCPService(url=ha_mcp_url, access_token=supervisor_token)
                mcp_client = await self.mcp_service.initialize()
                logger.info("✅ Home Assistant MCP Client initialized")
            else:
                logger.warning("⚠️ SUPERVISOR_TOKEN not set, skipping Home Assistant MCP integration")
        except Exception as e:
            logger.warning(f"⚠️ Failed to initialize Home Assistant MCP Client: {e}")
        
        # Initialize audio recording before the handler so its pipeline can
        # grant exactly one connection ownership of the shared file recorder.
        self.audio_recording_service = AudioRecordingService(
            enable_recording=enable_recording,
            sample_rate=24000,
            chunk_duration_seconds=30,
            output_dir="recordings"
        )

        # Wake events: false-wake labels and (opt-in) captures. What is stored
        # is an explicit choice (wake_capture); a guest-mode entity turns all
        # storage off while it is on. See app/wake_events.py.
        capture_config = CaptureConfig.from_env()
        self.wake_events = WakeEventStore(
            capture_config,
            instance=os.environ.get("INSTANCE_NAME", ""),
            guest_mode=self._guest_mode_active,
        )
        logger.info(
            f"🗂️ wake capture: {capture_config.mode} "
            f"(unlabeled TTL {capture_config.unlabeled_ttl_days} d, labeled TTL "
            f"{capture_config.labeled_ttl_days} d, flag window {capture_config.flag_window_s:.0f} s)"
        )
        self.device_auth = DeviceAuth.from_env()
        self.device_auth.log_startup()

        # Initialize WebSocket handler
        self.websocket_handler = WebSocketHandler(
            host=websocket_host,
            port=websocket_port,
            session_manager=self.session_manager,
            audio_recording_service=self.audio_recording_service,
            follow_up_ms=follow_up_ms,
            follow_up_open_delay_ms=follow_up_open_delay_ms,
            follow_up_hold=follow_up_hold,
            wake_open_delay_ms=wake_open_delay_ms,
            playback_prebuffer_ms=playback_prebuffer_ms,
            output_lead_buffer_ms=output_lead_buffer_ms,
            wake_events=self.wake_events,
            device_auth=self.device_auth,
            trigger_capture=_env_bool("TRIGGER_CAPTURE", False),
        )
        # Several Voice PEs on one instance (app/device_config.py).
        self.announce_port = int(os.environ.get("ANNOUNCE_PORT", "0") or 0)
        self.device_directory = DeviceDirectory.from_env().checked(
            self.websocket_handler.port, self.announce_port or None)
        self.websocket_handler.device_directory = self.device_directory
        from .ha_sensors import PUBLISHER as _SENSORS
        # A configured device publishes its own sensor.voicepe_<name>_* set,
        # so a device keeps its sensor names when it moves onto this instance.
        _SENSORS.device_names = {p.name for p in self.device_directory.profiles}
        if self.device_directory:
            mappings = self.device_directory.timer_ring_mappings()
            if mappings:
                # Configured devices first; the timer_ring_entities option
                # still names devices that are not configured.
                existing = os.environ.get("TIMER_RING_ENTITIES", "").strip()
                os.environ["TIMER_RING_ENTITIES"] = ",".join(x for x in (mappings, existing) if x)
            for line in self.device_directory.describe():
                logger.info(f"🏠 device {line}")
        logger.info(
            f"🔁 Follow-up window: {follow_up_listen_seconds}s "
            f"({'enabled' if follow_up_ms > 0 else 'disabled — turn-based'}), "
            f"hold on speech {'on' if follow_up_hold else 'off'}, "
            f"mic-open delay {follow_up_open_delay_ms}ms, "
            f"wake-open delay {wake_open_delay_ms}ms, "
            f"playback prebuffer {playback_prebuffer_ms}ms, "
            f"output lead buffer {output_lead_buffer_ms}ms"
        )
        # Speaker probes are created per connection when a session starts.
        self.speaker_male_name = speaker_male_name
        self.speaker_female_name = speaker_female_name
        self.male_only_tools = male_only_tools
        if speaker_male_name or speaker_female_name:
            logger.info(
                f"🗣️ Speaker context enabled: male={speaker_male_name or '-'} "
                f"female={speaker_female_name or '-'}"
                f"{f', male-only tools: {sorted(male_only_tools)}' if male_only_tools else ''}"
            )
        elif male_only_tools:
            logger.warning("⚠️ male_only_tools set but no speaker names configured — gate inactive")

        # Surface enrolled voice prints in HA from boot (not just after builds).
        try:
            from .ha_sensors import PUBLISHER as _PUB
            spawn(_PUB.voice_prints(), "voice-prints-publish")
        except Exception:
            pass

        # Voice timers: backend-owned registry, device rings via TIMER_RING_ENTITY.
        self.timer_registry = TimerRegistry()

        # Voice enrollment (fork): guided on-device voice capture, always available.
        self.enrollment_recorder = EnrollmentRecorder()
        self.websocket_handler.enrollment_recorder = self.enrollment_recorder
        tts_style = os.environ.get("TTS_STYLE", "").strip()
        self.enrollment_conductor = EnrollmentConductor(
            self.enrollment_recorder,
            self.websocket_handler.send_json_to,
            self.websocket_handler.send_bytes_to,
            openai_api_key,
            phrase=os.environ.get("ENROLLMENT_PHRASE", "").strip(),
            tts_voice=os.environ.get("ENROLLMENT_TTS_VOICE", "fable").strip() or "fable",
            tts_style=tts_style,
        )

        # Slow-tool acknowledgements + audible errors (app/spoken_prompts.py).
        prompt_voice = pick_voice(
            os.environ.get("TTS_VOICE", ""), openai_voice,
            os.environ.get("ENROLLMENT_TTS_VOICE", ""),
        )
        self.spoken_prompts = SpokenPrompts(
            TTSCache(openai_api_key, prompt_voice, tts_style),
            play=self._play_prompt,
            slow_tools=_env_list("SLOW_TOOLS", ",".join(DEFAULT_SLOW_TOOLS)),
            enabled=_env_bool("SLOW_TOOL_ACK", True),
            # Fast local reads that must never be announced, whatever their
            # measured median. A spoken "One moment." before a GetDateTime is
            # not only pointless, it played out of the Workshop speaker on
            # 2026-10-07, retriggered the device's own wake word, and the
            # resulting new wake cancelled the answer.
            silent_ack_tools=_env_list("ACK_SILENT_TOOLS", ",".join(DEFAULT_SILENT_ACK_TOOLS)),
            names=(speaker_male_name, speaker_female_name),
        )
        self.speak_errors = _env_bool("SPEAK_ERRORS", True)
        self._last_error_spoken = {}
        self.websocket_handler.turn_error_speaker = self._speak_turn_error
        # Warm-up starts after _install_live_cost_controls() below has decided
        # which voice renders the prompts.
        self.live_voice_renderer = None

        # Consequential-action confirmations (app/action_gate.py).
        self.action_gate = ActionGate(
            rules=_env_list("CONFIRM_ACTIONS", "lock,garage,gate,door,alarm"),
            extra_tools=_env_list("CONFIRM_TOOLS"),
            directory=EntityDirectory(self._fetch_ha_states, self._fetch_ha_area_entities),
        )
        if self.action_gate.enabled:
            logger.info(
                f"🔐 confirmation required for: {sorted(self.action_gate.rules)}"
                + (f" + tools {sorted(self.action_gate.extra_tools)}" if self.action_gate.extra_tools else "")
            )
        self.websocket_handler.enrollment_conductor = self.enrollment_conductor

        # Auto-build the voice print when enrollment finishes (fork, 0.16.5):
        # recording alone used to require a manual `python3 -m app.build_voiceprint`
        # step that most users never found — enrollments silently did nothing.
        # Now: build in a worker thread, tell the user out loud, and warn when
        # the enrolled name isn't in the speaker_*_name options (recognition
        # stays inactive until it is).
        async def _auto_build_voiceprint(info):
            person, path = (info.get("person") or "").strip(), info.get("path")
            if not person or not path or (info.get("seconds") or 0) < 20:
                return
            from .build_voiceprint import build
            from .ha_sensors import PUBLISHER
            try:
                result = await asyncio.to_thread(build, person, [path])
            except Exception as e:
                logger.warning(f"⚠️ voice-print auto-build failed: {e!r}")
                return
            if not result["ok"]:
                logger.warning(f"⚠️ voice-print for '{person}': {result['error']}")
                await self.enrollment_conductor._say(
                    "I couldn't build a reliable voice print from that session — "
                    "there wasn't enough clear speech. Say 'train my voice' to try again.")
                return
            logger.info(f"🪪 voice print built for '{person}' ({result['chunks']} chunks) → {result['path']}")
            known = {n.strip().lower() for n in (
                os.environ.get("SPEAKER_MALE_NAME", ""), os.environ.get("SPEAKER_FEMALE_NAME", "")) if n.strip()}
            if person.lower() in known:
                await self.enrollment_conductor._say(
                    f"Your voice print is ready, {person.capitalize()}. I'll recognize you from now on.")
            else:
                logger.warning(
                    f"⚠️ '{person}' is enrolled but not in speaker_male_name/speaker_female_name — "
                    "recognition inactive until the add-on configuration names this person")
                await self.enrollment_conductor._say(
                    f"Your voice print is built, {person.capitalize()} — one more step: add your name "
                    "to the speaker settings in the add-on configuration, then restart it.")
            await PUBLISHER.voice_prints()
        self.enrollment_conductor.on_finished = _auto_build_voiceprint
        # Timers: personalized spoken expiry via the conductor's TTS lane,
        # owner from the live speaker verdict, wake-ack from the serializer.
        async def _guarded_say(text, device_id=None):
            # Speak on ONE device. With several connected, "the device" is
            # whichever was named, else the one most recently spoken to.
            # Suppress that device's inbound mic while the announcement plays
            # (+ tail) so the assistant can't hear itself and reply.
            if self._speaker_owner_for(device_id) is not None:
                # One queue for the device: the line plays at the next
                # boundary, never inside a reply, and the mic echo guard
                # follows its lifecycle (websocket_handler._observe_owner).
                pcm = await self.enrollment_conductor._tts(text, device_id)
                played = await self._play_owned(pcm, device_id, "announce",
                                                wait="finished", keep=True)
                if played is not None:
                    return played
            ser = self.websocket_handler.serializer_for(device_id)
            import time as _t
            if ser is not None:
                ser.suppress_inbound_until = _t.monotonic() + 3600
            try:
                return await self.enrollment_conductor._say(text, device_id=device_id)
            finally:
                if ser is not None:
                    ser.suppress_inbound_until = _t.monotonic() + 1.2
        self.timer_registry.announcer = _guarded_say

        async def _coach_line(pcm, device_id):
            if self._speaker_owner_for(device_id) is None:
                return None
            return await self._play_owned(pcm, device_id, "coach", wait="finished")
        self.enrollment_conductor.play_owned = _coach_line
        self.timer_registry.get_owner = lambda device_id: self._speaker_name(
            self.websocket_handler.resolve_device(device_id)
        )
        def _last_wake(device_id: str) -> float:
            connection = self.websocket_handler.resolve_device(device_id)
            ser = connection.serializer if connection else None
            if ser is None:
                return 0.0
            return max(
                getattr(ser, "_last_wake_mono", 0.0),
                getattr(ser, "_last_button_mono", 0.0),
                getattr(ser, "_last_interrupt_mono", 0.0),
            )

        self.timer_registry.last_wake = _last_wake
        self.timer_registry.allow_legacy_ring = lambda device_id: (
            len(self.websocket_handler.devices) == 1
            and self.websocket_handler.resolve_device(device_id) is not None
        )

        # Announce endpoint (fork): a LAN route back to the device so the
        # household's agent can speak results of long-running work. Reuses the
        # guarded announcer above; off unless both port and token are set.
        announce_port = self.announce_port
        announce_token = os.environ.get("ANNOUNCE_TOKEN", "").strip()
        # Background task results (router mode) use the same guarded lane
        # when no session is open (app/live_tasks.py, ``announce`` route).
        self._task_announcer = _guarded_say
        if announce_token:
            # The instance's own port, plus one per device that has its own
            # (an announcement there without a device_id is for that device).
            ports = [(announce_port, None)] if announce_port else []
            ports += [(port, self.device_directory.by_announce_port(port).name)
                      for port in self.device_directory.announce_ports() if port != announce_port]
            for port, device in ports:
                try:
                    await start_announce_server(
                        port, announce_token, _guarded_say,
                        lambda device_id: self.websocket_handler.resolve_device(device_id) is not None,
                        # A result for a pending background task (router mode) lands
                        # in the conversation, not on the bare announcement lane.
                        task_sink=deliver_external_result,
                        default_device_id=device,
                    )
                except OSError as e:
                    if device is None:
                        raise
                    # One device's busy port never takes the others down.
                    logger.error(f"🚨 device {device}: cannot listen for announcements on port {port} "
                                 f"({e.strerror or e}); that device gets none on its own port")
            if not ports:
                logger.warning("⚠️ announce endpoint needs BOTH announce_port and announce_token — disabled")
        elif announce_port:
            logger.warning("⚠️ announce endpoint needs BOTH announce_port and announce_token — disabled")

        # Store configuration for session creation
        self.openai_api_key = openai_api_key
        self.vad_threshold = vad_threshold
        self.vad_prefix_padding_ms = vad_prefix_padding_ms
        self.vad_silence_duration_ms = vad_silence_duration_ms
        self.turn_detection_type = turn_detection_type
        self.vad_eagerness = vad_eagerness
        self.interrupt_response = interrupt_response
        self.semantic_vad_create_response = semantic_vad_create_response
        self.enable_disconnect_tool = enable_disconnect_tool
        self.transcription_language = transcription_language
        self.transcription_model = transcription_model
        self.instructions = instructions
        self.model = openai_model
        self.voice = openai_voice
        self.voice_runtime = voice_runtime
        self.websocket_handler.speaker_owner_enabled = voice_runtime == LIVE
        self.live_config = live_config
        # Must come after voice_runtime/live_config are set: it reads both to
        # decide whether this process needs an on-demand session gate and a
        # spend cutoff at all.
        self._install_live_cost_controls()
        if self.voice_runtime == LIVE and self.live_config is not None and self.live_config.router:
            from app.live_router import HaIntentRecognizer, set_known_names
            set_known_names([speaker_male_name, speaker_female_name])
            self.ha_intents = HaIntentRecognizer(os.environ.get("SUPERVISOR_TOKEN", ""))
            spawn(self.ha_intents.warm(), "ha-intents-warm")
            # What the home has and where each satellite is, from Home
            # Assistant's own registries and Assist prompt (app/ha_household.py).
            from app.ha_household import HouseholdDirectory, fetch_assist_prompt
            token = os.environ.get("SUPERVISOR_TOKEN", "")
            self.household = HouseholdDirectory(
                self.ha_intents.command if token else None,
                (lambda: fetch_assist_prompt(token)) if token else None,
                auto_expose=os.environ.get("AUTO_EXPOSE", "").strip().lower() == "true")
            self.household.ensure_fresh()
            # Optional household snapshot for the backend (off unless
            # live_context_entities is set; app/live_context.py).
            from app.live_context import parse_entities
            self.live_context_entities = parse_entities(os.environ.get("LIVE_CONTEXT_ENTITIES", ""))
            if self.live_context_entities:
                logger.info(f"🏠 household snapshot: {len(self.live_context_entities)} "
                            "entities read at each wake for the backend")
            logger.info(
                "🧭 GPT-Live router mode: requests are routed by the add-on (Home Assistant "
                "local intents first, then the backend with all tools); the voice speaks "
                "only verified results"
            )
        spawn(self._warm_prompts(), "prompts-warm")
        self.openai_speed = openai_speed
        self.max_output_tokens = max_output_tokens
        self.noise_reduction = noise_reduction
        self.mcp_tool_allowlist = mcp_tool_allowlist
        self.mcp_client = mcp_client
        self.enable_web_search = enable_web_search
        self.web_search_model = web_search_model

        logger.info("✅ Application initialized - ready to accept WebSocket connections")
    
    def _ha_token(self) -> str:
        return os.environ.get("SUPERVISOR_TOKEN", "")

    async def _fetch_ha_states(self) -> list:
        """Home Assistant's state list (entity directory for the action gate)."""
        token = self._ha_token()
        if not token:
            return []
        import httpx
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                "http://supervisor/core/api/states",
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            return response.json()

    async def _fetch_ha_area_entities(self, area: str, domain: str) -> list:
        """Ask Home Assistant for the entity ids it assigns to one area/domain."""
        token = self._ha_token()
        if not token:
            return []
        import json
        import re
        import httpx
        safe_domain = re.sub(r"[^a-z0-9_]", "", str(domain).lower())
        if not safe_domain:
            return []
        template = (
            "{{ area_entities(" + json.dumps(str(area)) + ") "
            "| select('match', '^" + safe_domain + "\\.') | list | tojson }}"
        )
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                "http://supervisor/core/api/template",
                headers={"Authorization": f"Bearer {token}"},
                json={"template": template},
            )
            response.raise_for_status()
            result = response.json()
            return result if isinstance(result, list) else []

    def _guest_mode_active(self) -> bool:
        """True while the optional guest-mode entity is on (cached, refreshed async)."""
        entity = os.environ.get("GUEST_MODE_ENTITY", "").strip()
        if not entity:
            return False
        import time as _t
        state = self._guest_state
        if _t.monotonic() - state["checked"] > 30:
            state["checked"] = _t.monotonic()
            try:
                spawn(self._refresh_guest_mode(entity), "guest-mode-refresh")
            except RuntimeError:
                pass
        return state["value"]

    async def _refresh_guest_mode(self, entity: str) -> None:
        token = self._ha_token()
        if not token:
            return
        try:
            import httpx
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.get(
                    f"http://supervisor/core/api/states/{entity}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                response.raise_for_status()
                on = response.json().get("state") == "on"
        except Exception as e:
            logger.debug(f"guest-mode check failed: {e!r}")
            return
        if on != self._guest_state["value"]:
            logger.info(f"🙈 guest mode {'ON — nothing is stored' if on else 'off'}")
        self._guest_state["value"] = on

    async def _warm_prompts(self) -> None:
        try:
            await self.spoken_prompts.warm()
        except Exception as e:
            logger.debug(f"prompt warm-up failed: {e!r}")
        conductor = getattr(self, "enrollment_conductor", None)
        if conductor is not None:
            # Retry until every line is ready, so a session starts at once
            # instead of rendering a missing line while the user waits.
            total = len({t for t, _ in conductor.script()})
            for attempt in range(5):
                try:
                    ready = await conductor.prepare()
                except Exception as e:
                    logger.warning(f"⚠️ voice training guidance not prepared: {e!r}")
                    ready = 0
                if ready >= total:
                    logger.info(f"🎓 voice training guidance ready ({ready} of {total} lines)")
                    break
                logger.warning(f"⚠️ voice training guidance: {ready} of {total} lines ready; retrying")
                await asyncio.sleep(60)

    def _speaker_owner_for(self, device_id):
        """The device's speaker owner, or None (the Realtime runtime, or no device)."""
        from app.speaker_owner import SpeakerOwner
        resolve = getattr(getattr(self, "websocket_handler", None), "resolve_device", None)
        if resolve is None:
            return None
        try:
            connection = resolve(device_id)
        except Exception:
            return None
        owner = getattr(connection, "speaker_owner", None)
        return owner if isinstance(owner, SpeakerOwner) else None

    async def _play_owned(self, pcm: bytes, device_id, kind: str, **kwargs):
        """Through the speaker owner: a bool, or None to use the transport's path."""
        play = getattr(self.websocket_handler, "play_owned", None)
        if play is None:
            return None
        result = await play(pcm, device_id, kind, **kwargs)
        return result if isinstance(result, bool) else None

    async def _play_prompt(self, pcm: bytes, device_id: str) -> bool:
        """Play a cached prompt on one device with the inbound mic suppressed."""
        if self._speaker_owner_for(device_id) is not None:
            # A clip in the device's queue: dropped if it cannot start within
            # 0.5 s or its turn already had an acknowledgement; the reply
            # behind it flows on without a filler wait.
            played = await self._play_owned(pcm, device_id, "clip")
            if played is not None:
                return played
        import time as _t
        from app.output_lead_buffer import PROMPT_LEAD_IN_SILENCE_MS, prompt_send_plan
        ser = self.websocket_handler.serializer_for(device_id)
        if ser is not None:
            ser.suppress_inbound_until = (_t.monotonic() + len(pcm) / 48000.0
                                          + PROMPT_LEAD_IN_SILENCE_MS / 1000.0 + 1.2)
            ser.begin_out_of_band()
        try:
            # A lead burst, like every reply's (app/output_lead_buffer.py): a
            # cold device otherwise drops the start of the prompt.
            resolved = self.websocket_handler.resolve_device(device_id)
            lead_ms = self.websocket_handler.output_lead_ms_for(
                resolved.device_id if resolved is not None else device_id) or 0
            for data, sleep_after in prompt_send_plan(pcm, lead_ms):
                if not await self.websocket_handler.send_bytes_to(data, device_id):
                    return False
                if sleep_after:
                    await asyncio.sleep(sleep_after)
            return True
        finally:
            if ser is not None:
                ser.end_out_of_band()

    def _install_live_cost_controls(self) -> None:
        """Arm the on-demand session lifetime and the spend cutoff (Live only).

        On the Realtime runtime this installs nothing: Realtime sessions are
        billed per response, so an idle one is free and its lifetime is
        deliberately the device connection's.
        """
        if self.voice_runtime != LIVE or self.live_config is None:
            return
        policy = self.live_config.session_policy()
        ledger = self.live_config.spend_ledger()
        self.websocket_handler.live_session_policy = policy
        self.websocket_handler.live_spend_ledger = ledger
        self.websocket_handler.device_ledger_factory = self._device_ledger
        self.websocket_handler.budget_refusal_speaker = self._speak_budget_refusal
        self._install_live_voice_prompts(ledger)
        logger.warning(
            "💵 GPT-Live COST MODEL: $%.2f per connected session minute, billed per "
            "second, and idle time inside an open session counts. Sessions are "
            "on demand: opened by a wake, closed after %.0fs idle / %.0fs "
            "follow-up / %.0fs with nothing audible, hard maximum %.0fs "
            "($%.3f worst case per session). Daily cutoff: %g session-minutes "
            "or $%g, whichever comes first — then turns are REFUSED until the "
            "window rolls. Delegated backend tokens are billed separately.",
            USD_PER_SESSION_MINUTE, policy.idle_s, policy.followup_s,
            policy.max_silent_s, policy.max_session_s,
            self.live_config.worst_case_session_usd,
            ledger.max_session_minutes_per_day, ledger.max_usd_per_day,
        )
        if ledger.max_session_minutes_per_day <= 0 and ledger.max_usd_per_day <= 0:
            logger.error(
                "🚨 BOTH GPT-Live spend caps are disabled "
                "(live_max_session_minutes_per_day and live_max_usd_per_day are 0). "
                "Nothing will stop a runaway session from billing; set at least one."
            )

    def _device_profile(self, device_id):
        if not device_id:
            return None
        profile_for = getattr(getattr(self, "websocket_handler", None), "profile_for", None)
        if profile_for is not None:
            return profile_for(device_id)
        directory = getattr(self, "device_directory", None)
        return directory.get(device_id) if directory else None

    def _room_for(self, device_id: str) -> str:
        """The room the OpenClaw bridge announces a late answer to."""
        profile = self._device_profile(device_id)
        if profile is not None:
            return (profile.room or profile.name).strip().lower()
        return os.environ.get("INSTANCE_NAME", "").strip().lower()

    def _device_ledger(self, profile):
        """A device with its own caps is charged on its own ledger file;
        a cap it leaves unset is the instance's."""
        from app.live_cost import LEDGER_PATH, LiveSpendLedger
        path = None
        if LEDGER_PATH:
            root, ext = os.path.splitext(LEDGER_PATH)
            path = f"{root}_{profile.name}{ext}"
        ledger = LiveSpendLedger(
            max_session_minutes_per_day=(profile.live_max_session_minutes_per_day
                                         if profile.live_max_session_minutes_per_day is not None
                                         else self.live_config.max_session_minutes_per_day),
            max_usd_per_day=(profile.live_max_usd_per_day if profile.live_max_usd_per_day is not None
                             else self.live_config.max_usd_per_day),
            path=path,
        )
        logger.info(f"💵 {profile.name}: its own GPT-Live caps, {ledger.max_session_minutes_per_day:g} "
                    f"session-minutes / ${ledger.max_usd_per_day:g} per day")
        if ledger.max_session_minutes_per_day <= 0 and ledger.max_usd_per_day <= 0:
            # 0 disables a cap (as on the instance); with both off nothing
            # stops this device's sessions from billing.
            logger.error(
                f"🚨 device {profile.name}: BOTH GPT-Live spend caps are disabled (0). "
                "Nothing will stop a runaway session on this device from billing; set at least one."
            )
        return ledger

    def _live_config_for(self, connection):
        """The Live config with this device's voice, when it has its own."""
        profile = self._device_profile(connection.device_id)
        voice = live_voice_for(profile.voice) if profile is not None and profile.voice else None
        return dataclasses.replace(self.live_config, voice=voice) if voice else self.live_config

    def _install_live_voice_prompts(self, ledger) -> None:
        """Every spoken prompt in the Live voice (decision of 2026-10-11).

        The speech endpoint does not offer the Live-only voices, so the
        fillers, errors, the spend refusal, timer expiries, announcements and
        enrollment guidance are rendered by a Live session in the assistant's
        own voice (app/live_voice_prompts.py), billed on the same ledger and
        cached. The speech endpoint remains only as the named fallback for a
        line the user must hear when that voice is unreachable.
        """
        prompts = getattr(self, "spoken_prompts", None)
        conductor = getattr(self, "enrollment_conductor", None)
        if prompts is None:
            return
        voice = self.live_config.voice
        if not voice:
            logger.info(
                "🎙️ no explicit Live voice is configured, so spoken prompts use the "
                "speech endpoint voice %r", prompts.tts.voice,
            )
            # A device with a voice of its own still hears its prompts in it.
            self._install_device_prompt_voices(prompts, conductor, None)
            return
        from .live_voice_prompts import LiveVoiceRenderer

        renderer = LiveVoiceRenderer(
            getattr(self, "openai_api_key", ""), model=self.live_config.model,
            backend_model=self.live_config.backend_model, voice=voice,
            reasoning_effort=self.live_config.reasoning_effort, ledger=ledger,
        )
        caches = [prompts.tts]
        if conductor is not None:
            caches.append(conductor.tts)
        for cache in caches:
            cache.live_voice = voice
            cache.live_renderer = renderer
        self.live_voice_renderer = renderer
        self._install_device_prompt_voices(prompts, conductor, voice)
        logger.info(
            "🎙️ spoken prompts, progress fillers, errors, the spend refusal, timers, "
            "announcements and enrollment guidance are rendered in the Live voice %r; "
            "the speech endpoint voice %r is used only when that voice is unreachable "
            "and the line must be heard", voice, prompts.tts.voice,
        )

    def _install_device_prompt_voices(self, prompts, conductor, voice: Optional[str]) -> None:
        """A configured device with its own voice or its own caps hears its
        prompts (fillers, errors, the spend refusal, timers, announcements)
        in its own voice, rendered on its own ledger."""
        from .live_voice_prompts import LiveVoiceRenderer
        from .spoken_prompts import TTSCache

        caches: dict = {}   # (device name, cache role) -> TTSCache
        self._device_prompt_renderers = []
        for profile in self.device_directory.profiles:
            device_voice = live_voice_for(profile.voice) if profile.voice else None
            if not (device_voice or voice):
                continue   # no Live voice to render in: the speech endpoint's applies
            if not profile.has_own_caps and (not device_voice or device_voice == voice):
                continue
            renderer = LiveVoiceRenderer(
                getattr(self, "openai_api_key", ""), model=self.live_config.model,
                backend_model=self.live_config.backend_model, voice=device_voice or voice,
                reasoning_effort=self.live_config.reasoning_effort,
                ledger=self.websocket_handler.ledger_for(profile.name),
                device_id=f"prompt-render-{profile.name}",
            )
            self._device_prompt_renderers.append(renderer)
            for role, base in (("prompts", prompts.tts), ("conductor", getattr(conductor, "tts", None))):
                if base is None:
                    continue
                caches[(profile.name, role)] = TTSCache(
                    base.api_key, base.voice, base.style, cache_dir=base.cache_dir, model=base.model,
                    live_voice=device_voice or voice, live_renderer=renderer)
            logger.info(f"🎙️ device {profile.name}: spoken prompts in the Live voice "
                        f"{device_voice or voice!r}, rendered on its own ledger")
        if not caches:
            return

        def _for(role):
            def lookup(device_id):
                connection = self.websocket_handler.resolve_device(device_id)
                name = connection.device_id if connection is not None else device_id
                profile = self.websocket_handler.profile_for(name)
                return caches.get((profile.name, role)) if profile is not None else None
            return lookup

        prompts.tts_for = _for("prompts")
        prompts.extra_caches = [c for (_, role), c in caches.items() if role == "prompts"]
        if conductor is not None:
            conductor.tts_for = _for("conductor")

    async def _speak_budget_refusal(self, connection, reason: str) -> None:
        """Tell the user out loud that the spend cutoff refused the turn.

        Silence here would be indistinguishable from a broken assistant, and
        the one thing an operator must learn from a refused turn is that it was
        refused on purpose.
        """
        from app.live_cost import is_close_unconfirmed
        logger.error(f"⛔ turn refused on {connection.device_id}: {reason}")
        # A refusal while an unconfirmed close is held is a pause, not a limit.
        key = "error_close_pending" if is_close_unconfirmed(reason) else "error_budget"
        spoken = False
        if self.speak_errors and self.spoken_prompts is not None:
            spoken = await self.spoken_prompts.say(key, connection.device_id)
        if not spoken:
            await connection.send_json({"type": "error", "audible": True, "kind": key})
        try:
            phase_emitter = getattr(connection, "phase_emitter", None)
            if phase_emitter is not None:
                await phase_emitter.force_idle("spend cutoff refused the turn")
        except Exception as e:
            logger.debug(f"could not idle the device after a refused turn: {e!r}")

    async def _speak_turn_error(self, connection, reason: str) -> None:
        """Explain a turn-ending error out loud, but only for a turn the user started."""
        if not self.speak_errors:
            return
        import time as _t
        timeline = getattr(connection, "turn_timeline", None)
        turns = list(getattr(timeline, "history", []) or [])
        if timeline is not None and timeline.current is not None:
            turns.append(timeline.current)
        recent = [t for t in turns if _t.monotonic() - t.started < 60 and "first_audio_sent" not in t.stamps]
        if not recent:
            return
        last = self._last_error_spoken.get(connection.device_id, -1e9)
        if _t.monotonic() - last < 30:
            return
        self._last_error_spoken[connection.device_id] = _t.monotonic()
        key = classify_error(reason)
        logger.info(f"🔊 telling the user about a failed turn ({key})")
        spoken = await self.spoken_prompts.say(key, connection.device_id)
        if not spoken:
            # Firmware plays its error chime for audible errors.
            await connection.send_json({"type": "error", "audible": True, "kind": key})

    def _speaker_name(self, connection) -> Optional[str]:
        """Return the current speaker name for one connection."""
        probe = getattr(connection, "speaker_probe", None)
        return probe.verdict_name() if probe else None
    
    async def create_openai_service(self, connection):
        """Create the model session for ONE device, in the configured runtime.

        This used to assign the single `self.openai_service`, so a second
        device connecting replaced the first device's live session and wiped
        its conversation. It now returns a fresh service that belongs to the
        calling connection and to nothing else.

        The tool set, the handler registrations and every safety gate are
        assembled by the shared helpers below; only the session object differs
        between the Realtime and GPT-Live runtimes.

        Args:
            connection: The DeviceConnection the session will serve. Its
                transport is needed so device-scoped tools act on that device.

        Returns:
            A newly created SafeRealtimeLLMService or OpenAILiveLLMService.
        """
        client_id = connection.device_id
        if self._pipeline_lock is None:
            self._pipeline_lock = asyncio.Lock()

        async with self._pipeline_lock:
            if client_id is None:
                logger.warning("⚠️ No client_id provided to create_openai_service")

            # Create new session
            if client_id:
                logger.info(f"🆕 Creating new OpenAI Session for Client {client_id}...")
            else:
                logger.info("🆕 Creating new OpenAI Session...")

            # Cache context from this DEVICE's previous session (if it is
            # reconnecting) so the conversation survives the reconnect.
            if client_id and self.session_manager.get_current_service(client_id) is not None:
                try:
                    self.session_manager.cleanup_before_new_session(client_id)
                    logger.debug(f"Cached context from previous session for client {client_id}")
                except Exception as e:
                    logger.warning(f"⚠️ Error caching context from old service for client {client_id}: {e}")

            all_tools, mcp_tools_schema = await self._assemble_tools()
            # devices[].tool_denylist: this device is not offered those tools
            # (the tool wrapper also refuses them, app/tool_guards.py).
            all_tools = self._tools_for_device(all_tools, connection)

            if self.voice_runtime == LIVE:
                service = self._create_live_service(connection, all_tools)
            else:
                service = self._create_realtime_service(all_tools)
            self._attach_guards(service, connection)
            logger.info(f"✅ OpenAI Service created: {type(service).__name__}")

            await self._register_tool_handlers(service, connection, mcp_tools_schema)

            # Register service with session manager
            if client_id:
                self.session_manager.set_current_service(client_id, service)

            if self.voice_runtime != LIVE:
                self._preseed_context(service)

            logger.info("✅ New OpenAI Session created")
            return service

    async def _assemble_tools(self):
        """Every tool definition the model may call, in Realtime function shape."""
        # Collect all tool definitions for session properties. The
        # disconnect_client tool is opt-in (see enable_disconnect_tool): by
        # default we do NOT expose it, so the model can't hang up the device
        # mid-conversation.
        all_tools = []
        if self.enable_disconnect_tool:
            all_tools.append(get_disconnect_tool_definition())

        # Web search tool (optional). Lets the model look things up online via
        # a secondary OpenAI Responses web_search call in the handler.
        if self.enable_web_search:
            all_tools.append(get_web_search_tool_definition())

        # Voice enrollment tool (fork): guided voice-training capture.
        all_tools.append(get_enrollment_tool_definition())
        all_tools.append(get_false_alarm_tool_definition())
        all_tools.extend(get_timer_tool_definitions())
        all_tools.extend(get_memory_tool_definitions())
        if self.action_gate is not None and self.action_gate.enabled:
            all_tools.append(get_confirm_tool_definition())
        # Direct OpenClaw escalation (fork): with OPENCLAW_URL set the tool
        # is native (no HA-MCP 60s cap); the same-named MCP tool is skipped
        # below so the model sees exactly one ask_openclaw.
        if openclaw_url():
            all_tools.append(get_openclaw_tool_definition())
            all_tools.append(get_recall_tool_definition())
            # "Text would be great" after an explanation's acknowledgement.
            all_tools.append(get_text_delivery_tool_definition())
            if discussions_enabled():
                all_tools.extend(get_discussion_tool_definitions())

        # Get MCP tool definitions if available
        mcp_tools_schema = None
        if self.mcp_client:
            try:
                logger.info("🔧 Fetching MCP tool definitions...")
                mcp_tools_schema = await self.mcp_client.get_tools_schema()

                # Convert MCP tool schemas to OpenAI format, applying the
                # optional allow-list so the realtime session isn't flooded
                # with ha-mcp's 80+ tools.
                exposed = 0
                for function_schema in mcp_tools_schema.standard_tools:
                    if self.mcp_tool_allowlist and function_schema.name not in self.mcp_tool_allowlist:
                        continue
                    if openclaw_url() and is_openclaw_mcp_duplicate(function_schema.name):
                        continue
                    if self.action_gate is not None:
                        self.action_gate.tool_descriptions[function_schema.name] = (
                            function_schema.description or ""
                        )
                    openai_tool = {
                        "type": "function",
                        "name": function_schema.name,
                        "description": function_schema.description,
                        "parameters": {
                            "type": "object",
                            "properties": function_schema.properties,
                            "required": function_schema.required
                        }
                    }
                    all_tools.append(openai_tool)
                    exposed += 1

                if self.mcp_tool_allowlist:
                    logger.info(f"✅ Fetched {len(mcp_tools_schema.standard_tools)} MCP tools, exposing {exposed} per allow-list")
                else:
                    logger.info(f"✅ Fetched {len(mcp_tools_schema.standard_tools)} MCP tools")
            except Exception as e:
                logger.warning(f"⚠️ Failed to fetch MCP tool definitions: {e}")
        return all_tools, mcp_tools_schema

    def _conversation_instructions(self) -> str:
        """The shared prompt: operator instructions + memory + admission policy."""
        return (
            self.instructions
            + memory_instructions()
            + (TOOL_ACK_INSTRUCTIONS if self.spoken_prompts and self.spoken_prompts.enabled else "")
            + (CONFIRMATION_INSTRUCTIONS if self.action_gate and self.action_gate.enabled else "")
            + turn_admission_instructions()
        )

    def _create_realtime_service(self, all_tools):
        """The OpenAI Realtime session (unchanged legacy runtime)."""
        # Create session properties with audio configuration
        from pipecat.services.openai.realtime.events import (
            SessionProperties,
            AudioConfiguration,
            AudioInput,
            AudioOutput,
            TurnDetection,
            SemanticTurnDetection,
            InputAudioTranscription,
            InputAudioNoiseReduction,
        )

        # Turn detection: semantic_vad (recommended — semantic end-of-turn,
        # echo-resistant, doesn't cut the user off) or classic server_vad.
        if self.turn_detection_type == "semantic_vad":
            turn_detection = SemanticTurnDetection(
                eagerness=self.vad_eagerness,
                # create_response=True (default): the SERVER creates a
                # response on every detected end-of-turn. This is required for
                # multi-turn conversation. Pipecat 0.0.97's
                # OpenAIRealtimeLLMService._handle_context only auto-creates a
                # response for the FIRST context (turn 1) and after tool
                # results (its else-branch just updates the context); a plain
                # 2nd/3rd user turn therefore gets NO response unless the
                # server makes it. We previously set this False to stop a
                # turn-1 double-response (server + Pipecat first-context both
                # creating → `conversation_already_has_active_response`), but
                # that silently broke every turn after the first (device hung
                # in "thinking"). True is the correct trade: the server drives
                # all user-turn responses; Pipecat still creates the post-tool
                # response via _process_completed_function_calls. To stop the
                # turn-1 double (server + Pipecat-first-context both creating →
                # conversation_already_has_active_response), run() seeds
                # self._context once at startup with a kickoff LLMRunFrame, so
                # the user's first real turn hits the else-branch too.
                create_response=self.semantic_vad_create_response,
                interrupt_response=self.interrupt_response,
            )
        else:
            turn_detection = TurnDetection(
                type="server_vad",
                threshold=self.vad_threshold,
                prefix_padding_ms=self.vad_prefix_padding_ms,
                silence_duration_ms=self.vad_silence_duration_ms,
            )

        # Optionally pin the input-transcription language to stop the model
        # drifting between languages (e.g. "nl"). Empty -> auto-detect.
        # transcription_model picks the STT used for the transcript text.
        transcription = (
            InputAudioTranscription(
                model=self.transcription_model,
                language=self.transcription_language,
            )
            if self.transcription_language
            else None
        )

        # Optional near/far-field input noise reduction (helps the VAD reject
        # background noise / residual speaker leak). None = off (default).
        noise_reduction = (
            InputAudioNoiseReduction(type=self.noise_reduction)
            if self.noise_reduction
            else None
        )

        session_properties = SessionProperties(
            # Voice-instructed memory: standing household notes are folded
            # into the instructions at every session creation.
            instructions=self._conversation_instructions(),
            # Cap the reply length: bounds runaway monologues + per-response
            # output-token cost. None = unlimited (the API default "inf").
            max_output_tokens=self.max_output_tokens,
            audio=AudioConfiguration(
                input=AudioInput(
                    turn_detection=turn_detection,
                    transcription=transcription,
                    noise_reduction=noise_reduction,
                ),
                # speed is a post-generation playback rate (0.25-1.5, 1.0 = normal).
                output=AudioOutput(voice=self.voice, speed=self.openai_speed)
            ),
            tools=all_tools
        )

        if self.turn_detection_type == "semantic_vad":
            logger.info(
                f"🎚️ Turn detection: semantic_vad (eagerness={self.vad_eagerness}, "
                f"create_response={self.semantic_vad_create_response}, "
                f"interrupt_response={self.interrupt_response})"
                + (f", transcription={self.transcription_model} (lang={self.transcription_language})" if self.transcription_language else " (transcription off)")
            )
        else:
            logger.info(
                f"🎚️ Turn detection: server_vad (threshold={self.vad_threshold}, "
                f"silence_duration_ms={self.vad_silence_duration_ms})"
                + (f", transcription={self.transcription_model} (lang={self.transcription_language})" if self.transcription_language else " (transcription off)")
            )

        logger.info(f"🔧 Creating session with {len(all_tools)} tools: {[tool.get('name', 'unknown') for tool in all_tools]}")

        # Create new service instance
        return SafeRealtimeLLMService(
            api_key=self.openai_api_key,
            model=self.model,
            session_properties=session_properties,
            start_audio_paused=False
        )

    def _create_live_service(self, connection, all_tools):
        """The GPT-Live session (app/live_service.py), seeded with recent history."""
        from app.live_service import OpenAILiveLLMService
        from app.live_protocol import history_to_session_input

        history = []
        if connection.device_id and self.session_manager is not None:
            history = history_to_session_input(
                self.session_manager.restorable_messages(connection.device_id)
            )
        logger.info(
            f"🔧 Creating GPT-Live session with {len(all_tools)} backend tools: "
            f"{[tool.get('name', 'unknown') for tool in all_tools]}"
            + (f", {len(history)} restored messages" if history else "")
        )
        if self.live_config.router:
            return self._create_live_router_service(connection, all_tools, history)
        return OpenAILiveLLMService(
            api_key=self.openai_api_key,
            config=self._live_config_for(connection),
            instructions=live_conversation_instructions(self._conversation_instructions(), all_tools),
            backend_instructions=live_backend_instructions(
                self.live_config.backend_instructions,
                confirmations=bool(self.action_gate and self.action_gate.enabled),
                # Keep the spoken persona byte-for-byte unchanged on the Live
                # frontend. The backend needs household memory and tool policy,
                # not a duplicate copy of voice/style rules it never speaks.
                trusted_context=memory_instructions(),
            ),
            tools=all_tools,
            history=history,
            audio_capture_ms=self.live_config.audio_capture_ms,
            stream_replies=self.live_config.stream_replies,
            # The session is opened by a wake, not by this connection. See
            # app/live_session_gate.py: GPT-Live bills per connected second and
            # idle time counts, so nothing but a real turn may open a socket.
            on_demand=True,
        )

    def _create_live_router_service(self, connection, all_tools, history):
        """GPT-Live in router mode (app/live_router.py): client delegation, the
        add-on routes and runs every request, every tool stays offered."""
        import time as _t
        from app.live_service import OpenAILiveLLMService
        from app.live_router import (
            DISCUSSION_BACKEND_RULE, ROUTER_BACKEND_INSTRUCTIONS, BackendRouter, TurnRouter)
        from app.live_cost import USD_PER_SESSION_SECOND, SessionCharge

        # The handler can be a bare stand-in (tests, or a service built before
        # the handler is wired); its instance ledger then applies.
        ledger_for = getattr(self.websocket_handler, "ledger_for", None)
        ledger = (ledger_for(connection.device_id) if ledger_for is not None
                  else getattr(self.websocket_handler, "live_spend_ledger", None))
        device_id = connection.device_id or "device"

        def _charge(stat: dict) -> None:
            # Backend tokens count against the same daily cutoff as voice time,
            # converted at the voice rate (a conservative token estimate).
            if ledger is None or not stat.get("usd"):
                return
            ledger.record(SessionCharge(
                device_id=device_id, session_id="router-backend",
                seconds=float(stat["usd"]) / USD_PER_SESSION_SECOND,
                reason="router backend tokens", closed_at=_t.time(),
            ))

        custom = (self.live_config.backend_instructions or "").strip()
        household = getattr(self, "household", None)
        backend = BackendRouter(
            self.openai_api_key,
            model=self.live_config.backend_model,
            instructions=ROUTER_BACKEND_INSTRUCTIONS
            + (DISCUSSION_BACKEND_RULE if discussions_enabled() and openclaw_url() else "")
            + (f"\n\nOperator instructions:\n{custom}" if custom else ""),
            tools=all_tools,
            service_tier=self.live_config.service_tier or "priority",
            cache_key=f"voicepe-router-{device_id}",
            on_usage=_charge,
            static_context=household.block if household is not None else None,
        )
        # Household snapshot (app/live_context.py): fetched as each session
        # opens, read by the backend's volatile context only if already there.
        from app.live_context import HouseholdSnapshot
        snapshot = HouseholdSnapshot(getattr(self, "live_context_entities", []),
                                     token_getter=self._ha_token)
        # The asking satellite goes with every local recognition, so Home
        # Assistant resolves "the lights" to that device's room (haintent).
        # Who is speaking (app/speaker_context.py), read per turn: the probe
        # is attached to the connection and resets on every wake.
        from app.speaker_context import router_note

        def _speaker_note() -> str:
            note = router_note(getattr(connection, "speaker_probe", None))
            return f"\n{note}" if note else ""

        router = TurnRouter(backend, recognizer=self.ha_intents,
                            context=lambda: router_context() + _speaker_note() + snapshot.block(),
                            device_id=connection.device_id or None, household=household,
                            satellite_ip=getattr(getattr(getattr(connection, "websocket", None),
                                                         "client", None), "host", None),
                            local_state_reads=not any(t.rsplit("__", 1)[-1] == "GetLiveContext"
                                                      for t in getattr(self, "male_only_tools", ())))
        shared = lambda: self.instructions + memory_instructions()  # noqa: E731
        service = OpenAILiveLLMService(
            api_key=self.openai_api_key,
            config=self._live_config_for(connection),
            instructions=lambda: live_router_instructions(shared(), all_tools),
            backend_instructions="",
            tools=all_tools,
            history=history,
            audio_capture_ms=self.live_config.audio_capture_ms,
            admit_complete_replies=False,
            router=router,
            on_demand=True,
        )
        recognizer = self.ha_intents

        def _on_opening() -> None:
            # At every wake: a fresh HA socket before the first recognition
            # (a stale one stalled past the budget), the directory refreshed
            # when stale, and the household snapshot.
            if recognizer is not None:
                spawn(recognizer.warm(), "ha-intents-warm")
            if household is not None:
                household.ensure_fresh()
            if snapshot.enabled:
                snapshot.start()
        if recognizer is not None or household is not None:
            service.on_session_opening = _on_opening
        elif snapshot.enabled:
            service.on_session_opening = snapshot.start
        service.household_snapshot = snapshot
        prompts = self.spoken_prompts
        if prompts is not None:
            service.on_fallback_ack = prompts.say_fallback_ack
        if ledger is not None:
            service.router_allowed = lambda: ledger.check().allowed
        fast_model = getattr(self.live_config, "fast_chat_model", "")
        if fast_model:
            # Plain chat skips the pre-result hold (app/live_classifier.py).
            # One small Responses call per routed utterance, never a Live
            # session; its tokens count against the same daily cutoff.
            from app.live_classifier import ChatClassifier, classifier_usage_usd

            def _charge_classifier(usage: dict) -> None:
                _charge({"usd": classifier_usage_usd(fast_model, usage)})

            service.chat_classifier = ChatClassifier(
                self.openai_api_key, model=fast_model,
                cache_key=f"voicepe-classifier-{device_id}", on_usage=_charge_classifier)
        # Background task delivery (app/live_tasks.py). The announcement lane
        # is the guarded announcer (rendered in the Live voice); a text goes
        # through the OpenClaw bridge's verified iMessage sender. The reopen
        # route is bound by websocket_handler, next to the session gate.
        announcer = getattr(self, "_task_announcer", None)
        if announcer is not None:
            service.on_task_announce = announcer
        # A text the user asks for (an explanation) needs only the bridge: it
        # resolves the identified speaker's first name to its own iMessage
        # route, else its default owner route. ``live_task_imessage_to`` is an
        # optional override, and the only thing that puts a text into the
        # fallback chain for ordinary results (unchanged).
        destination = service.task_policy.imessage_to
        if openclaw_url():
            service.on_task_text = lambda text, recipient="": send_task_message(text, destination, recipient)
            if destination:
                service.on_task_message = lambda text: send_task_message(text, destination)
        return service

    def _tools_for_device(self, all_tools, connection):
        profile = (getattr(connection, "profile", None)
                   or self._device_profile(getattr(connection, "device_id", None)))
        patterns = profile.denied_tool_patterns if profile is not None else []
        if not patterns:
            return all_tools
        def name_of(tool):
            return tool.get("name", "") if isinstance(tool, dict) else getattr(tool, "name", "")

        kept = [t for t in all_tools if not tool_denied(patterns, name_of(t))]
        if len(kept) != len(all_tools):
            logger.info(f"⛔ {connection.device_id}: not offering {len(all_tools) - len(kept)} denied tool(s)")
        return kept

    def _attach_guards(self, service, connection) -> None:
        """Per-connection state the shared tool guards and hooks read."""
        service.speaker_probe = None
        service.male_only_tools = set()
        connection.turn_liveness = TurnLiveness()
        service.turn_liveness = connection.turn_liveness
        service.device_id = connection.device_id
        service.turn_timeline = connection.turn_timeline
        service.action_gate = self.action_gate
        service.spoken_prompts = self.spoken_prompts
        profile = (getattr(connection, "profile", None)
                   or self._device_profile(connection.device_id))
        service.denied_tool_patterns = profile.denied_tool_patterns if profile is not None else []
        if service.denied_tool_patterns:
            logger.info(f"⛔ tools denied on {connection.device_id}: {service.denied_tool_patterns}")
        if self.speaker_male_name or self.speaker_female_name:
            connection.speaker_probe = SpeakerProbe(
                self.speaker_male_name, self.speaker_female_name
            )
            connection.speaker_probe.device_id = connection.device_id
            service.speaker_probe = connection.speaker_probe
            service.male_only_tools = self.male_only_tools

    async def _register_tool_handlers(self, service, connection, mcp_tools_schema) -> None:
        """Bind every tool handler to this connection's service (both runtimes)."""
        # Register disconnect tool handler (only when the tool is exposed)
        if self.enable_disconnect_tool:
            disconnect_tool_handler = create_disconnect_tool_handler(connection.transport)
            service.register_function("disconnect_client", disconnect_tool_handler)
            logger.info("✅ Registered disconnect tool handler")

        # Register web search tool handler (only when the tool is exposed)
        if self.enable_web_search:
            service.register_function(
                "web_search",
                create_web_search_tool_handler(self.openai_api_key, self.web_search_model),
            )
            logger.info(f"✅ Registered web_search tool handler (model={self.web_search_model})")

        # Register voice enrollment tool handler (fork). The speaker-name
        # getter lets the tool default to the voice-identified person.
        def _current_speaker_name():
            return self._speaker_name(connection)

        service.register_function(
            "voice_enrollment", create_enrollment_tool_handler(
                self.enrollment_conductor, connection.device_id, _current_speaker_name
            ),
        )
        logger.info("✅ Registered voice_enrollment tool handler")
        service.register_function(
            "mark_false_wake",
            create_false_alarm_tool_handler(self.wake_events, connection.device_id),
        )
        if self.action_gate is not None and self.action_gate.enabled:
            service.register_function(
                "confirm_action", self._create_confirm_handler(service)
            )
        register_timer_tools(service, self.timer_registry, connection.device_id)

        def _memory_author():
            probe = getattr(connection, "speaker_probe", None)
            return probe.memory_author() if probe else None

        register_memory_tools(service, _memory_author)
        logger.info("✅ Registered timer + memory tools")

        # Register MCP tool handlers if available
        if self.mcp_client and mcp_tools_schema:
            try:
                await self.mcp_client.register_tools_schema(mcp_tools_schema, service)
                logger.info(f"✅ Registered {len(mcp_tools_schema.standard_tools)} MCP tool handlers")
            except Exception as e:
                logger.warning(f"⚠️ Failed to register MCP tool handlers: {e}")
        # MUST come AFTER register_tools_schema: pipecat registers a handler
        # for EVERY MCP tool (our allow-list/dedup only trims the definitions
        # sent to the model, not handler registration), so a same-named
        # ask_openclaw script silently rebinds the tool back onto the HA MCP
        # path and its 60s cap. Observed live 2026-07-13: "It failed. I
        # couldn't send the text" at exactly 60s — while the text sent fine.
        if openclaw_url():
            register_openclaw_tool(service, connection.device_id, self._room_for(connection.device_id))
            logger.info("✅ Registered DIRECT ask_openclaw tool after the MCP handlers "
                        "(bypassing the HA MCP 60s cap)")
            if discussions_enabled():
                register_discussion_tools(service)
                logger.info("✅ Registered discussion tools (discussions_enabled)")

    def _create_confirm_handler(self, service):
        gate = self.action_gate

        async def confirm_action(params) -> None:
            confirm_id = str((params.arguments or {}).get("confirm_id") or "")
            device_id, user_seq, wake_seq = service.gate_context()
            settled = getattr(service, "confirmation_reply_is_settled", None)
            if callable(settled) and not settled():
                error = ("the user's reply is still being transcribed; wait for the utterance "
                         "to finish, then retry confirm_action")
                logger.info(f"🔐 confirmation deferred on {device_id}: {error}")
                await params.result_callback({"error": error})
                return
            affirmative = getattr(service, "confirmation_reply_is_affirmative", None)
            is_affirmative = affirmative() if callable(affirmative) else True
            reply_start = getattr(service, "confirmation_reply_source_start_ms", None)
            reply_start_ms = reply_start() if callable(reply_start) else None
            pending, error = gate.take(
                confirm_id, device_id, user_seq, wake_seq, affirmative=is_affirmative,
                reply_source_start_ms=reply_start_ms,
            )
            if pending is None:
                logger.info(f"🔐 confirmation refused on {device_id}: {error}")
                await params.result_callback({"error": error})
                return
            logger.info(f"🔐 confirmed on {device_id}: {pending.summary}")
            await pending.handler(replace_arguments(params, pending.function_name, pending.arguments))

        return confirm_action

    def _preseed_context(self, service) -> None:
        """Stop pipecat speaking spontaneously on a brand-new session.

        pipecat 0.0.97's `_handle_context` does `if not self._context: ...
        await self._create_response()` — the very first context it sees
        triggers a real, audible reply. With semantic_vad the SERVER also
        creates a response per user turn, so the first real turn would
        double-create → `conversation_already_has_active_response`.

        Pre-setting an empty context sends the first real turn down the else
        branch instead, so there is no double and no startup speech. This runs
        per SESSION rather than once at startup: with a session per device,
        every new connection has its own service that would otherwise greet
        the room unprompted on connect.

        Args:
            service: The freshly created service.
        """
        if not (self.turn_detection_type == "semantic_vad" and self.semantic_vad_create_response):
            return
        try:
            from pipecat.processors.aggregators.llm_context import LLMContext
            if getattr(service, "_context", None) is not None:
                return
            service._context = LLMContext()
            # pipecat re-sends the context's messages as ConversationItemCreate
            # events on the first _create_response. On a fresh realtime session
            # OpenAI already builds the conversation from the live audio + tool
            # flow, so that re-injects items it has — which made the first
            # post-tool reply come out as meaningless filler. Instructions are
            # sent separately via _update_settings() on session.created, so
            # clearing this is safe.
            if hasattr(service, "_llm_needs_conversation_setup"):
                service._llm_needs_conversation_setup = False
            logger.info("🌱 Pre-seeded empty context (no spontaneous greeting on connect)")
        except Exception as e:
            logger.warning(f"⚠️ Could not pre-seed context (turn-1 double may occur): {e}")
    
    def build_web_app(self):
        """Build the FastAPI app that accepts device connections.

        The listening socket used to belong to a single pipecat
        WebsocketServerTransport, which closes the incumbent connection every
        time a new one arrives. Owning the socket here means each accepted
        connection can get its own transport, session and pipeline, so devices
        no longer evict one another.

        Returns:
            The configured FastAPI application.
        """
        from fastapi import FastAPI, WebSocket

        web_app = FastAPI(title="Voice PE Realtime backend")

        def _on_client_disconnected(connection):
            if self.session_manager:
                self.session_manager.handle_client_disconnect(
                    connection.device_id, connection.openai_service
                )

        @web_app.websocket("/{path:path}")
        async def device_endpoint(websocket: WebSocket, path: str):
            # The previous transport accepted every path. Keep that compatibility
            # for firmware configured with a non-root WebSocket URL.
            await self.websocket_handler.serve_connection(
                websocket,
                on_client_disconnected=_on_client_disconnected,
            )

        from fastapi import Request

        @web_app.get("/healthz")
        async def healthz(request: Request):
            """Liveness and a device count; ids only for an authorized caller."""
            body = {"status": "ok", "devices": len(self.websocket_handler.devices)}
            auth = self.device_auth
            if auth is not None and auth.authorizes_request(
                request.headers.get("authorization", ""),
                [os.environ.get("ANNOUNCE_TOKEN", "").strip()],
            ):
                body["device_ids"] = self.websocket_handler.devices.ids()
            return body

        return web_app

    async def run(self) -> None:
        """Run the application."""
        import uvicorn

        await self.initialize()

        # No pipeline is built here any more. There is no process-wide session
        # to build one around: each device brings its own when it connects.
        self.websocket_handler.openai_service_factory = self.create_openai_service

        web_app = self.build_web_app()
        # The instance's port, plus one per configured device that keeps the
        # port it had on its own add-on copy (app/device_config.py).
        main_port = self.websocket_handler.port
        ports = [main_port] + self.device_directory.extra_ports(main_port)
        servers = []
        for port in ports:
            config = uvicorn.Config(
                web_app,
                host=self.websocket_handler.host,
                port=port,
                log_level="warning",
                # The add-on installs its own signal handling; uvicorn's would
                # fight with it and with the per-connection pipeline runners.
                lifespan="off",
            )
            server = uvicorn.Server(config)
            server.install_signal_handlers = lambda: None
            servers.append((port, server))

        logger.info(
            f"✅ Listening for devices on ws://{self.websocket_handler.host}:"
            f"{', '.join(str(p) for p in ports)}/ (multi-device; a device port that "
            "cannot be bound is reported below and skipped)"
        )
        try:
            await self._serve_ports(servers, main_port)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Fatal error: {e}", exc_info=True)
        finally:
            await self.cleanup()

    async def _serve_ports(self, servers, main_port: int) -> None:
        """Serve every (port, uvicorn server) pair until shutdown.

        uvicorn exits the process when it cannot bind. For a device's own
        port that would take every device down, so only the instance's port
        is fatal; a device whose port is busy is logged and skipped."""
        async def _serve(port, server):
            try:
                await server.serve()
            except (OSError, SystemExit) as e:
                if port == main_port:
                    raise
                device = self.device_directory.by_port(port)
                logger.error(f"🚨 device {device.name if device else port}: cannot listen on port {port} "
                             f"({e!r}); it can still connect on port {main_port} with ?device_id=")

        await asyncio.gather(*(_serve(port, server) for port, server in servers))

    async def cleanup(self) -> None:
        """Cleanup resources."""
        logger.info("Cleaning up application...")

        if self.websocket_handler:
            try:
                await self.websocket_handler.cleanup()
            except Exception as e:
                logger.warning(f"⚠️ Error cleaning up WebSocket handler: {e}")

        if self.audio_recording_service:
            self.audio_recording_service.cleanup()

        for device_renderer in getattr(self, "_device_prompt_renderers", []):
            try:
                await device_renderer.close("shutdown")
            except Exception as e:
                logger.debug(f"device prompt renderer close failed: {e!r}")
        renderer = getattr(self, "live_voice_renderer", None)
        if renderer is not None:
            try:
                await renderer.close("shutdown")
            except Exception as e:
                logger.warning(f"⚠️ Error closing the Live voice render session: {e}")

        logger.info("✅ Application cleanup complete")


async def main() -> None:
    """Main entry point."""
    # Developer test rig only (experiment_mode): cold A/B overrides
    # are applied to the environment before any configuration is read.
    from app import experiment_overrides
    experiment_overrides.apply_startup(os.environ)
    app = Application()

    try:
        await app.run()
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
