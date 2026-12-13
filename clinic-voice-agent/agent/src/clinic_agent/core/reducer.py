"""Phase 10 — the pure reducer. This is the engine.

    reduce(state: CallState, event: Event) -> tuple[CallState, list[Action]]

Zero I/O. No network, no clock, no logging, no randomness. Everything time-dependent arrives
on the event (``event.t``); every identifier is derived from a counter in the state. That is
not stylistic — three things depend on it:

1. **Deterministic replay.** ``recorder.replay()`` feeds a recorded call's events back through
   this function in CI. Same events in, same state and same action sequence out, in
   milliseconds, with no audio and no API keys. It is the Phase-10 exit criterion and the
   Tier-1 eval in Phase 16.
2. **Speculative execution (Phase 14).** Because turn boundaries are decided here rather than
   emerging from a linear frame pipeline, the loop can start an LLM request on a partial
   transcript and cancel it if the caller keeps talking. Inside Pipecat's frame chain that is
   not expressible.
3. **Granular failover (Phase 15).** Provider degradation is just another event, so the
   degradation ladder becomes testable logic instead of try/except scattered across adapters.

The reducer owns conversation history, so LLM adapters are stateless and any single request is
reproducible from the action alone.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import date
from typing import Any

from ..intents import HANDLED_INTENTS, Intent, needs_clarification, resolve_intent
from ..prompts import (
    EMERGENCY_RESPONSE,
    HANDOFF_LINE,
    HANDOFF_UNAVAILABLE_LINE,
    SYSTEM_ERROR_LINE,
    TOOL_FILLER_LINE,
    caller_context_note,
    greeting_for,
)
from ..scheduling_tools import CALLER_SCOPED_TOOLS, VERIFICATION_REQUIRED_TOOLS
from . import events as ev
from .actions import (
    Action,
    CancelLLM,
    CancelSpeech,
    ClassifyIntent,
    EndCall,
    InvokeTool,
    LoadCallerMemory,
    Speak,
    StartLLM,
    TransferToHuman,
)
from .closing import is_farewell
from .intent import detect_emergency
from .llm_router import select_tier
from .state import CallState, Phase
from . import voice_dialogue as voice
from . import report_requests as reports

# Flush a sentence to TTS as soon as its terminating punctuation is followed by whitespace —
# the whitespace is the proof the sentence is complete rather than mid-token. This is what
# recovers the streaming behavior Pipecat gave for free: the caller hears the first sentence
# while the model is still generating the second.
_BOUNDARY = re.compile(r"[.!?।\n]+(?=\s)")
_WORD_BEFORE_PERIOD = re.compile(r"([A-Za-z]+)\.$")

# Periods that are not sentence ends. Without this the splitter cuts "with Dr. Aisha Patel?"
# into "with Dr." and "Aisha Patel?" — observed on the first end-to-end run of this engine.
# Every provider in the clinic is a "Dr.", so it happened on essentially every booking.
_ABBREVIATIONS = frozenset(
    {
        "dr", "mr", "mrs", "ms", "prof", "st", "rd", "ave", "blvd", "apt",
        "dept", "inc", "ltd", "jr", "sr", "vs", "etc", "approx", "fig", "min", "hr",
    }
)

# A clause with no terminal punctuation this long is flushed at a comma anyway. Without this a
# model that streams one long unpunctuated sentence produces total silence until it finishes.
_MAX_UNPUNCTUATED = 120

# How much of a reply must exist before a comma is good enough to start speaking on.
#
# The floor is set by underrun, not by taste: the opening chunk has to take LONGER TO SPEAK
# than the next burst of model output takes to ARRIVE, or the caller hears the reply stutter
# mid-phrase. Measured 2026-09-04, gaps between text deltas are 79-102 ms p50 and ~335 ms p95,
# and ~20 characters is about a second of speech -- comfortably clear. Going much lower trades
# a silence the caller notices for a gap the caller notices, which is not a trade.
#
# A plain constant, NOT an env var, and that is deliberate: `reduce()` is pure so that a
# recorded trace replays identically anywhere, and reading the environment here would make the
# same trace produce different Speak actions on a differently-configured machine. Tuning this
# is a one-line code change and a replay diff, which is the right amount of ceremony for a
# change to how the agent sounds. `0` disables the split.
_FIRST_CLAUSE_MIN_CHARS = 20

# A clause boundary worth breathing at. The em/en dash needs no following space: models write
# "Good to hear from you—I'm happy to help", and that dash is exactly where a person pauses.
_CLAUSE_BOUNDARY = re.compile(r"[,;:](?=\s)|[\u2014\u2013]")


def _is_sentence_end(segment: str) -> bool:
    """Whether the punctuation run ending ``segment`` really terminates a sentence."""
    if not segment.endswith("."):
        return True  # '!', '?' and newlines are never ambiguous
    match = _WORD_BEFORE_PERIOD.search(segment)
    if match is None:
        return True
    word = match.group(1)
    if len(word) == 1:
        return False  # an initial, e.g. "Aisha B. Patel"
    return word.lower() not in _ABBREVIATIONS


def _split_speakable(buffer: str, *, opening: bool = False) -> tuple[list[str], str]:
    """Split accumulated LLM text into complete sentences plus an unfinished remainder.

    ``opening`` means nothing has been spoken for this reply yet, which unlocks the
    clause-boundary split below. See :data:`_FIRST_CLAUSE_MIN_CHARS`.
    """
    chunks: list[str] = []
    pos = 0
    for match in _BOUNDARY.finditer(buffer):
        if match.start() < pos or not _is_sentence_end(buffer[: match.end()]):
            continue
        chunk = buffer[pos : match.end()].strip()
        if chunk:
            chunks.append(chunk)
        pos = match.end()
    remainder = buffer[pos:]

    # Phase 14: start speaking at the first CLAUSE of a reply rather than holding out for a
    # full sentence. Measured on the 2026-09-04 calls, the wait for a sentence-ending period
    # was 205-255 ms p50 -- most of the whole "speech queue" stage, and none of it TTS.
    #
    # Only the opening chunk, on purpose. Inside the body of a reply there is already audio
    # playing, so splitting earlier buys nothing and costs prosody; on the opening chunk the
    # alternative is silence. Every chunk still goes to the same Cartesia context with
    # `continue: true`, so the caller hears one continuous utterance either way.
    if opening and not chunks and _FIRST_CLAUSE_MIN_CHARS:
        match = _CLAUSE_BOUNDARY.search(remainder, _FIRST_CLAUSE_MIN_CHARS - 1)
        if match is not None:
            chunk = remainder[: match.end()].strip()
            if len(chunk) >= _FIRST_CLAUSE_MIN_CHARS:
                return [chunk], remainder[match.end() :]

    if not chunks and len(remainder) >= _MAX_UNPUNCTUATED:
        cut = remainder.rfind(",", 0, _MAX_UNPUNCTUATED)
        if cut > 0:
            chunks.append(remainder[: cut + 1].strip())
            remainder = remainder[cut + 1 :]

    return chunks, remainder


# A model may narrate its reasoning in <thinking> tags even when extended thinking is not
# enabled, and everything the reducer treats as text goes to TTS. On a live call one of these
# was spoken to the caller in full — including the internal hold UUID, which they heard as "a
# big number in a different format" and reasonably took for their confirmation code.
#
# Streaming makes this a state problem rather than a regex: the opening tag, the body, and the
# closing tag arrive in different deltas. So text from an OPEN tag onward is held back rather
# than spoken, and released only if a closing tag never comes (it is then dropped entirely) —
# the caller must never hear the inside of one of these.
_THINKING_BLOCK = re.compile(r"<thinking>.*?</thinking>", re.DOTALL | re.IGNORECASE)
_THINKING_OPEN = re.compile(r"<thinking>", re.IGNORECASE)
# A tag split across deltas ("…<thin"). Held one delta, then resolved either way.
_PARTIAL_TAG = re.compile(r"<[a-zA-Z/]{0,9}$")


def _strip_thinking(buffer: str) -> tuple[str, str]:
    """Split a buffer into (speakable, held-back). Pure.

    >>> _strip_thinking("Hi <thinking>secret</thinking> there")
    ('Hi  there', '')
    >>> _strip_thinking("Hi <thinking>half a thoug")
    ('Hi ', '<thinking>half a thoug')
    >>> _strip_thinking("Booking now<thin")
    ('Booking now', '<thin')
    """
    text = _THINKING_BLOCK.sub("", buffer)
    opened = _THINKING_OPEN.search(text)
    if opened:
        return text[: opened.start()], text[opened.start() :]
    partial = _PARTIAL_TAG.search(text)
    if partial:
        return text[: partial.start()], text[partial.start() :]
    return text, ""


def _text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _tool_result_block(tool_use_id: str, payload: Any) -> dict[str, Any]:
    """Anthropic tool_result block. Results are JSON-encoded because the API takes text."""
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": json.dumps(payload, default=str),
    }


def _ordered_results(state: CallState, extra: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Tool results ordered to match the assistant's tool_use blocks.

    Parallel tools finish out of order; keeping the reply aligned with the request order costs
    nothing and avoids depending on the API being lenient about it.
    """
    by_id = {b["tool_use_id"]: b for b in state.tool_results}
    by_id.update(extra)
    return [by_id[tid] for tid in state.committed_tool_ids if tid in by_id]


def _next_request(state: CallState) -> tuple[CallState, StartLLM]:
    """Allocate the next request id and build the StartLLM action for the current history.

    The tier is selected here — pure, from state — so it lands in the replayable action rather
    than being decided inside an adapter that reads environment variables.
    """
    seq = state.request_seq + 1
    request_id = f"req-{seq}"
    state = replace(
        state,
        request_seq=seq,
        request_id=request_id,
        turn_text="",
        speech_buffer="",
        turn_tool_uses=(),
        phase=Phase.THINKING,
    )
    tier, reason = select_tier(
        intent=state.intent, turn_index=state.turn_index, degraded=state.degraded
    )
    return state, StartLLM(
        request_id=request_id,
        messages=tuple(state.messages),
        tier=tier,
        intent=state.intent,
        routing_reason=reason,
        # Phase 13: what the engine knows about THIS caller that the static prompt cannot —
        # whether the number is on file, and whether a date of birth has been matched. It is
        # computed here, from state, so the model's instructions can never claim a caller is
        # verified when the gate below says they are not.
        context_note=caller_context_note(
            known=state.caller_known,
            upcoming=state.upcoming_appointments,
            verified=state.identity_verified,
            patient_name=state.patient_name,
        ) + ("\n" + voice.voice_instruction(state.voice_turn) if state.voice_turn else ""),
    )


def _open_utterance(state: CallState) -> tuple[CallState, str]:
    seq = state.utterance_seq + 1
    utterance_id = f"utt-{seq}"
    return replace(state, utterance_seq=seq, utterance_id=utterance_id), utterance_id


# Phase 15 — the degradation ladder's thresholds.
#
# Two, not one: a single failure is a blip that the retry in the adapter has already absorbed,
# and the model recovers from one bad tool result perfectly well ("sorry, let me try that
# again"). Two IN A ROW is a pattern the caller is now paying for.
#
# Three for the conversation-quality signals, because those are noisier: one unintelligible
# utterance is a cough, and a caller repeating themselves twice is normal on a phone line.
_FAILURES_BEFORE_TRANSFER = 2
_NO_MATCHES_BEFORE_TRANSFER = 3

# Below this, Deepgram is guessing. Sustained low confidence means the line, the accent, or the
# background noise is beyond this stack, and no amount of asking again fixes it.
_MIN_ASR_CONFIDENCE = 0.6


def _begin_transfer(
    state: CallState,
    reason: str,
    *,
    urgent: bool = False,
    line: str | None = HANDOFF_LINE,
) -> tuple[CallState, list[Action]]:
    """Decide a hand-off: abort what is in flight, say what is about to happen, stop taking turns.

    The transfer ACTION is deliberately not returned here. It fires from `_on_bot_stopped`,
    once the line has actually played — firing it now would cut the caller off mid-sentence,
    and on the emergency path that sentence is the 911 instruction.

    ``line=None`` is for the paths that have already spoken (the emergency script) or that
    cannot speak at all (a dead TTS provider).
    """
    if state.transferring:
        return state, []
    state, actions = _abort_in_flight(state)
    if line is not None:
        state, utterance_id = _open_utterance(state)
        actions.append(
            Speak(utterance_id=utterance_id, text=line, final=True, deterministic=True)
        )
        phase = Phase.SPEAKING if state.phase is not Phase.EMERGENCY else state.phase
    else:
        phase = state.phase
    state = replace(
        state,
        transfer_reason=reason,
        transfer_urgent=urgent,
        escalated=True,
        phase=phase,
    )
    if line is None:
        # Nothing will ever play, so nothing will ever end: fire now or never.
        return _fire_transfer(state, actions)
    return state, actions


def _fire_transfer(state: CallState, actions: list[Action]) -> tuple[CallState, list[Action]]:
    """Hand the transfer to the adapter. Idempotent — a call transfers at most once."""
    if state.transfer_fired or not state.transfer_reason:
        return state, actions
    return replace(state, transfer_fired=True), actions + [
        TransferToHuman(
            reason=state.transfer_reason,
            summary=_transfer_summary(state),
            urgent=state.transfer_urgent,
        )
    ]


def _transfer_summary(state: CallState) -> str:
    """What the human needs to know, and nothing a PHI boundary would object to.

    No name, no date of birth, no symptom text. Whoever picks up has the caller on the line and
    can ask; a summary is a routing aid, and it is written to logs and traces where a name is
    exactly what must not appear.
    """
    intent = state.intent.value if state.intent else "unclassified"
    parts = [
        f"reason={state.transfer_reason}",
        f"intent={intent}",
        f"turns={state.turn_index}",
        f"verified={state.identity_verified}",
        f"booked={state.booked}",
    ]
    if state.degraded:
        parts.append(f"degraded={'+'.join(state.degraded)}")
    return ", ".join(parts)


_PENDING_WRITE_TOOLS = frozenset({"confirm_booking", "reschedule_appointment", "cancel_appointment"})


def _has_pending_write(state: CallState) -> bool:
    """True while a booking mutation tool is awaiting its API receipt."""
    if not state.pending_tools:
        return False
    pending = set(state.pending_tools)
    blocks = list(state.turn_tool_uses)
    if state.messages and state.messages[-1].get("role") == "assistant":
        content = state.messages[-1].get("content")
        if isinstance(content, list):
            blocks.extend(content)
    return any(
        b.get("type") == "tool_use" and b.get("id") in pending and b.get("name") in _PENDING_WRITE_TOOLS
        for b in blocks
    )


def _abort_in_flight(state: CallState) -> tuple[CallState, list[Action]]:
    """Cancel whatever the engine is currently doing and leave history valid to resend.

    Called on barge-in, on a new caller utterance arriving mid-turn, and on hangup. The subtle
    part is dangling tool calls: if the assistant's tool_use message is already in ``messages``
    (``committed_tool_ids`` non-empty) every one of those ids needs a tool_result or the next
    request is rejected outright, so we synthesize cancellation results for the unfinished
    ones. If the request had not completed yet, nothing was committed and the whole partial
    turn is simply dropped — the in-flight ToolCompleted events are then ignored as stale.
    """
    actions: list[Action] = []
    if state.request_id:
        actions.append(CancelLLM(request_id=state.request_id))
    if state.utterance_id:
        actions.append(CancelSpeech(utterance_id=state.utterance_id))

    messages = state.messages
    if state.committed_tool_ids:
        cancelled = {
            tid: _tool_result_block(tid, {"ok": False, "error": "cancelled: caller interrupted"})
            for tid in state.pending_tools
        }
        blocks = _ordered_results(state, cancelled)
        if blocks:
            messages = messages + ({"role": "user", "content": blocks},)

    state = replace(
        state,
        messages=messages,
        request_id=None,
        utterance_id=None,
        turn_text="",
        speech_buffer="",
        turn_tool_uses=(),
        pending_tools=(),
        tool_results=(),
        committed_tool_ids=(),
        knowledge_language="",
        bot_speaking=False,
    )
    return state, actions


def _stale(state: CallState, request_id: str) -> bool:
    """True if this event belongs to a request that has already been superseded."""
    return state.request_id is None or state.request_id != request_id


def reduce(state: CallState, event: ev.Event) -> tuple[CallState, list[Action]]:
    """Advance the call by one event. Pure."""
    if state.phase is Phase.CLOSED and not isinstance(event, ev.CallStarted):
        return state, []

    handler = _HANDLERS.get(type(event))
    if handler is None:
        return state, []
    return handler(state, event)


# --- handlers ----------------------------------------------------------------------------


def _on_call_started(state: CallState, e: ev.CallStarted):
    return replace(
        state,
        call_id=e.call_id,
        mode=e.mode,
        clinic_name=e.clinic_name or state.clinic_name,
        phase=Phase.INIT,
        voice_turn=voice.VoiceTurn(date.fromisoformat(e.voice_date)) if e.voice_date else None,
    ), []


def _on_caller_present(state: CallState, e: ev.CallerPresent):
    """A caller is on the line — speak the greeting.

    The greeting is deterministic, never model-generated: the AI disclosure (and, on
    telephony, the call-recording consent) must be worded identically on every single call,
    which is a governance requirement, not a style preference.
    """
    if state.caller_present:
        return state, []
    state, utterance_id = _open_utterance(state)
    state = replace(
        state,
        caller_present=True,
        phase=Phase.GREETING,
        caller_phone=e.phone or "",
        # The LiveKit participant identity. Only ever used to transfer this caller's SIP leg;
        # it is not an identifier of the person and is never spoken or sent to a model.
        caller_identity=e.participant_id or "",
    )
    actions: list[Action] = [
        Speak(
            utterance_id=utterance_id,
            text=greeting_for(state.mode, state.clinic_name),
            final=True,
            deterministic=True,
        )
    ]
    # Ordered after the greeting deliberately: the lookup is fire-and-forget, and the caller
    # hears the disclosure whether or not the database answers.
    if e.phone:
        actions.append(LoadCallerMemory(phone=e.phone))
    return state, actions


def _on_caller_memory(state: CallState, e: ev.CallerMemoryLoaded):
    """Record what the ANI lookup found. Never changes the greeting, which has already been
    spoken and is deterministic by governance — it scopes the model's context from turn one."""
    return replace(
        state, caller_known=e.known, upcoming_appointments=e.upcoming_appointments
    ), []


def _on_speech_started(state: CallState, e: ev.SpeechStarted):
    turn = state.voice_turn
    if turn and turn.booking and turn.booking.readback_id and not turn.booking.ready:
        # A transcript can arrive after playback while containing speech uttered during it.
        booking = replace(turn.booking, readback_id="")
        state = replace(state, voice_turn=replace(turn, booking=booking))
    move = state.reschedule
    if move and move.readback_id and not move.ready:
        state = replace(state, reschedule=replace(move, readback_id=""))
    return replace(state, user_speaking=True), []


def _on_speech_stopped(state: CallState, e: ev.SpeechStopped):
    # The turn does not start here — it starts when STT finalizes. This event exists because
    # it is the honest start of the voice-to-voice latency clock (see metrics).
    return replace(state, user_speaking=False), []


def _on_speech_not_recognized(state: CallState, e: ev.SpeechNotRecognized):
    if state.phase is not Phase.LISTENING or state.user_speaking or state.transferring or state.pending_tools:
        return state, []
    line = "मुझे साफ़ सुनाई नहीं दिया। क्या आप दोहरा सकते हैं?" if (
        state.voice_turn and state.voice_turn.lang == "hi"
    ) else "I didn’t catch that. Could you say it again?"
    state, utterance_id = _open_utterance(state)
    return replace(state, phase=Phase.SPEAKING), [Speak(
        utterance_id=utterance_id, text=line, final=True, deterministic=True,
    )]


def _on_partial(state: CallState, e: ev.PartialTranscript):
    return replace(state, last_partial=e.text), []


_PERSONAL_FOLLOW_UP = re.compile(
    r"\bfollow[ -]?up\b(?=.{0,65}\b(?:on file|on record|my chart|my record)\b)"
    r"|\b(?:check|look up|what|see)\b.{0,55}\bmy follow[ -]?up\b", re.I,
)


_BOOKING_LOOKUP = re.compile(
    r"\b(?:when|what time|what day|which day|what date)\b.{0,28}\b(?:my|the next)\b.{0,14}\b(?:booking|appointment|visit|follow[ -]?up)\b"
    r"|\b(?:my|the next)\b.{0,14}\b(?:booking|appointment|visit)\b.{0,14}\b(?:when|what time|what day)\b"
    r"|\b(?:check|look up|tell me|do i have|show me)\b.{0,20}\b(?:my|any|upcoming|a confirmed)\b.{0,15}\b(?:appointments?|booking|visits?)\b"
    r"|\b(?:my|any) (?:next|upcoming) follow[ -]?ups?\b",
    re.I,
)
_BOOKING_EMAIL = re.compile(
    r"\b(?:resend|send|email|mail)\b.{0,35}\b(?:booking|appointment) confirmation\b"
    r"|\b(?:resend|send|email|mail)\b.{0,22}\b(?:my|the|that) confirmation\b", re.I,
)
_REPEAT_EMAIL = re.compile(r"^(?:(?:can|could|would) you )?(?:please )?(?:resend|send|email) (?:it|that)(?: to me)? again[.!?]*$", re.I)


def _booking_mode(state: CallState, text: str) -> str:
    negated = re.search(r"\b(?:don't|do not|never|stop)\b", text, re.I)
    status_question = re.search(r"\b(?:did|have|had) you\b.{0,12}\b(?:send|sent|mail|emailed)\b", text, re.I)
    if not (negated or status_question) and (
        _BOOKING_EMAIL.search(text) or (state.booking_reply_ref and (
            _REPEAT_EMAIL.fullmatch(text)
            or re.search(r"\b(?:send|mail|email) (?:me )?a confirmation\b", text, re.I)
        ))
    ):
        return "resend"
    change = voice.EXISTING_ACTION.search(text)
    if change and change.group().split()[0].lower() in {"reschedule","move","change"}:
        if not re.search(r"\b(?:how do|how can|don’t|don't|do not|never)\b", text, re.I):
            return "reschedule"
    if _BOOKING_LOOKUP.search(text) and not voice.EXISTING_ACTION.search(text):
        return "booking"
    return ""


def _fetch_confirmed_booking(state: CallState, actions: list[Action]):
    key = f"booking-read-{state.turn_index}"
    state = replace(state, phase=Phase.TOOL_WAIT, pending_tools=(key,))
    return state, actions + [InvokeTool(tool_call_id=key, name="list_appointments", arguments={
        "name": state.patient_name, "date_of_birth": state.verified_dob, "phone": state.caller_phone,
    })]


def _follow_up_turn(state: CallState, text: str, today: date, mode: str = ""):
    if any(key.startswith("follow-up-identity-") for key in state.pending_tools) or voice.FILLER.fullmatch(text):
        return state, []
    initial = state.follow_up_name is None
    if not initial and reports.EXIT.fullmatch(text):
        state = replace(state, follow_up_name=None, follow_up_dob="", follow_up_attempts=0,
                        record_lookup_mode="", booking_lookup_day="")
        return _commit_voice_speech(state, "Okay. What else can I help with?", "")
    state, actions = _abort_in_flight(state)
    name = reports.name_from(text, introduced=True)
    date_input = reports.date_text(text)
    dob, dob_issue = voice.parse_dob_status(date_input, today)
    other_person = reports.for_someone_else(text)
    if not name and not initial and not (mode or other_person or voice.APPOINTMENT_CONTEXT.search(text)):
        if date_input != text and dob:
            name = reports.name_from(text)
        elif not (dob or dob_issue or voice.DOB_WORDS.search(text) or voice.spoken_birth_day(text)):
            name = reports.name_from(text) if not state.follow_up_name or state.follow_up_attempts else (
                reports.name_correction(text, state.follow_up_name)
            )
    day = voice.parse_day(text, today) if mode in {"booking", "resend", "reschedule"} and not dob else state.booking_lookup_day
    recorded_name = voice.normalized(state.patient_name or "")
    can_reuse = state.identity_verified and state.verified_dob and recorded_name and not (
        (name and voice.normalized(name) != recorded_name) or other_person
        or (dob and dob != state.verified_dob)
    )
    state = replace(state, record_lookup_mode=mode or state.record_lookup_mode,
                    booking_lookup_day=day if day!="any" else "")
    if initial and mode in {"booking", "resend", "reschedule"} and can_reuse:
        return _fetch_confirmed_booking(replace(state, turn_index=state.turn_index+1), actions)
    saved_name = state.follow_up_name or ""
    saved_dob = state.follow_up_dob
    provided_details = bool(name or dob)
    name = name or ("" if other_person else saved_name)
    dob = dob or ("" if other_person or (name and saved_name and voice.normalized(name) != voice.normalized(saved_name)
                                        and not state.follow_up_attempts) else saved_dob)
    state = replace(state, follow_up_name=name, follow_up_dob=dob, turn_index=state.turn_index+1, identity_verified=False,
                    verified_dob="", patient_name="", follow_up_verified=False, booking_reply_ref="")
    if name and dob:
        repeated_mismatch = state.follow_up_attempts and (
            voice.normalized(name) == voice.normalized(saved_name) and dob == saved_dob
        )
        if not repeated_mismatch:
            key = f"follow-up-identity-{state.turn_index}"
            state = replace(state, phase=Phase.TOOL_WAIT, pending_tools=(key,), submitted_dobs=((key,dob),))
            return state, actions+[InvokeTool(tool_call_id=key,name="verify_identity",
                                              arguments={"name":name,"date_of_birth":dob})]
        if provided_details:
            state = replace(state, follow_up_name=None, follow_up_dob="", follow_up_attempts=0,
                            record_lookup_mode="", booking_lookup_day="")
            question = "Those details still don’t match. The front desk can help check what’s on the booking."
        else:
            question = "Could you correct the name or date of birth on the booking?"
    elif not name:
        question = "Sure, what name is the appointment under?" if initial and mode == "reschedule" else "What’s the patient’s full name?"
    else:
        question = "And what’s their date of birth?"
    state, speech = _commit_voice_speech(state, question, "")
    return state, actions+speech


def _reschedule_availability(state: CallState, day: str):
    change = state.reschedule
    assert change and change.appointment
    current = change.appointment.current
    args = {"date": day}
    # Hospital Twin slot IDs encode the doctor between the date and slot index.
    doctor = re.fullmatch(r"\d{8}(\d{3})\d", str(current.id))
    if doctor:
        args["provider_id"] = int(doctor[1])
    key = f"move-availability-{state.turn_index}"
    state = replace(state, reschedule=replace(change, slots=(), selected=None, ready=False, readback_id=""),
                    phase=Phase.TOOL_WAIT, pending_tools=(key,))
    return state, [InvokeTool(tool_call_id=key, name="check_availability", arguments=args)]


def _reschedule_readback(state: CallState, slot: voice.Slot):
    assert state.reschedule
    line = f"Move your appointment to {slot.when} IST with {slot.doctor}?"
    state, speech = _commit_voice_speech(state, line, "")
    return replace(state, reschedule=replace(state.reschedule, selected=slot,
                    readback_id=state.utterance_id or "", ready=False)), speech


def _reschedule_caller_turn(state: CallState, text: str, today: date):
    change = state.reschedule
    assert change
    if voice.FILLER.fullmatch(text):
        return state, []
    state, stopped = _abort_in_flight(state)
    state = replace(state, turn_index=state.turn_index+1)
    if reports.EXIT.fullmatch(text) or voice.NO.fullmatch(text):
        state, speech = _commit_voice_speech(replace(state,reschedule=None), "Okay, your appointment stays as booked.", "")
        return state, stopped+speech
    if not change.appointment:
        day = voice.parse_day(text,today)
        candidates = tuple(a for a in change.appointments if not day or day=="any" or a.day==day)
        chosen = voice.select_slot(text,tuple(a.current for a in candidates)).selected
        if chosen or (day and day!="any" and len(candidates)==1):
            appointment = next(a for a in candidates if not chosen or a.current==chosen)
            state, work = _reschedule_availability(replace(state,reschedule=replace(change,appointment=appointment)),appointment.day)
        else:
            state, work = _commit_voice_speech(state,"Which appointment should I move? Please tell me its current date and time.","")
        return state, stopped+work
    day = voice.parse_day(text,today)
    if day and day!="any" and not voice.confirms_appointment(text):
        state, work = _reschedule_availability(state,day)
        return state, stopped+work
    if change.selected and voice.confirms_appointment(text):
        if not change.ready:
            state,speech = _reschedule_readback(state,change.selected)
            return state,stopped+speech
        key = f"move-commit-{state.turn_index}"
        state = replace(state,phase=Phase.TOOL_WAIT,pending_tools=(key,))
        return state, stopped+[InvokeTool(tool_call_id=key,name="reschedule_appointment",arguments={
            "confirmation_id":change.appointment.reference,"new_slot_id":change.selected.id,
            "name":state.patient_name,"date_of_birth":state.verified_dob,"phone":state.caller_phone,
        })]
    if (chosen := voice.select_slot(text,change.slots).selected):
        state, speech = _reschedule_readback(state,chosen)
    else:
        state = replace(state,reschedule=replace(change,selected=None,readback_id="",ready=False))
        state, speech = _commit_voice_speech(state,"What time would you prefer?" if change.slots else "Which day works for you?","")
    return state, stopped+speech


def _on_final_transcript(state: CallState, e: ev.FinalTranscript):
    """A caller utterance is final: check for an emergency, then generate a reply."""
    text = e.text.strip()
    if text and state.phase is Phase.EMERGENCY:
        # Already handed off. Repeat the guidance rather than resuming a booking flow — an
        # automated scheduler should not be talking someone out of calling 911.
        state, utterance_id = _open_utterance(state)
        return state, [
            Speak(
                utterance_id=utterance_id,
                text=EMERGENCY_RESPONSE,
                final=True,
                deterministic=True,
            )
        ]
    if state.voice_turn:
        if emergency := detect_emergency(text):
            return _enter_emergency(state, text, emergency)
        if voice.HUMAN_REQUEST.search(text):
            return _begin_transfer(state, "caller_requested_human")
        if state.voice_turn.lookup == "missing" and voice.YES.fullmatch(text):
            return _begin_transfer(state, "clinic_info_unavailable")
        if voice.ignored_transcript(text, state.voice_turn):
            return state, []
        if state.voice_turn.operation == "confirm_booking":
            # A submitted write needs its receipt even if the caller starts speaking again.
            return state, []
    if not text:
        # Phase 15. An empty final is STT hearing something and making nothing of it. One is a
        # cough; three in a row is a line, an accent, or a room this stack cannot work with,
        # and asking a fourth time is not going to change that.
        misses = state.no_match_count + 1
        state = replace(state, no_match_count=misses)
        if misses >= _NO_MATCHES_BEFORE_TRANSFER:
            return _begin_transfer(state, "no_match")
        return state, []

    # Sustained low confidence is the same signal arriving through a different door: Deepgram
    # answered, but it is guessing. Reset on any confident turn — a single bad one mid-call is
    # normal on a phone line.
    if e.confidence is not None and e.confidence < _MIN_ASR_CONFIDENCE:
        weak = state.low_confidence_count + 1
        state = replace(state, low_confidence_count=weak)
        if weak >= _NO_MATCHES_BEFORE_TRANSFER:
            return _begin_transfer(state, "low_asr_confidence")
    else:
        state = replace(state, no_match_count=0, low_confidence_count=0)

    # THE EMERGENCY CHECK COMES FIRST, before any model request exists. detect_emergency is a
    # pure function, so this fires identically on every call, on every model, during a provider
    # outage, and while the API is timing out — and it replays from a trace with no network.
    # Nothing below this line gets to run if it matches.
    emergency = detect_emergency(text)
    if emergency is not None:
        return _enter_emergency(state, text, emergency)

    if voice.HUMAN_REQUEST.search(text):
        return _begin_transfer(state, "caller_requested_human")

    # Arm the hang-up once the business is done and the caller signs off. Gated on `booked`
    # because ending a call is irreversible: before an appointment exists, "no thanks" is a
    # caller declining a slot, not leaving. The turn below still runs — the agent gets to say
    # goodbye, and _on_bot_stopped drops the line once that has actually played.
    if state.booked and is_farewell(text):
        state = replace(state, closing=True)

    if state.transferring:
        # A hand-off is already under way. Starting a model turn here would have the agent
        # talking over the transfer it just promised. Placed AFTER the emergency block on
        # purpose: an emergency caller who keeps talking must keep hearing the 911 line.
        return state, []

    report = state.report_request
    if any(key.startswith(("booking-read-", "booking-resend-", "move-availability-", "move-commit-")) for key in state.pending_tools):
        return state, []
    if (report and report.pending_id) or _has_pending_write(state):
        return state, []
    if state.reschedule and e.local_date:
        return _reschedule_caller_turn(state,text,date.fromisoformat(e.local_date))
    mode = _booking_mode(state, text)
    category = reports.category(text) if not mode else ""
    if report and voice.HUMAN_REQUEST.search(text):
        return _begin_transfer(replace(state, report_request=None), "caller_requested_human")
    if report and (mode or (not reports.mentions_report(text) and (
        voice.BOOKING.search(text) or voice.EXISTING_ACTION.search(text) or voice.knowledge_question(text)
        or voice.info_topic(text) or voice.clock_question(text)
    ))):
        state = replace(state, report_request=None)
        report = None
    if category or report:
        return _report_caller_turn(replace(state, booking_reply_ref=""), text, category)

    if mode == "resend" and reports.email_preference(text) is False:
        state, actions = _abort_in_flight(state)
        state, speech = _commit_voice_speech(state, "I can email the confirmation to the verified address on file.", "")
        return state, actions + speech
    if e.local_date and (mode or state.follow_up_name is not None or (
        _PERSONAL_FOLLOW_UP.search(text) and not voice.BOOKING.search(text)
    )):
        return _follow_up_turn(state, text, date.fromisoformat(e.local_date), mode)
    if state.booking_reply_ref:
        state = replace(state, booking_reply_ref="")

    if not (state.voice_turn and state.voice_turn.booking) and voice.SOCIAL_CHECK_IN.fullmatch(text):
        state, actions = _abort_in_flight(state)
        state, speech = _commit_voice_speech(state, "Doing well, thanks for asking. How can I help?", "")
        return state, actions + speech
    if state.voice_turn is None and e.local_time and voice.clock_question(text):
        state, actions = _abort_in_flight(state)
        state, speech = _commit_voice_speech(state, f"It’s {e.local_time}.", "")
        return state, actions + speech

    if state.voice_turn is None and e.local_date and (
        voice.BOOKING.search(text) or voice.DOCTOR_AVAILABILITY.search(text)
    ) and not voice.EXISTING_ACTION.search(text):
        state = replace(state, voice_turn=voice.VoiceTurn(date.fromisoformat(e.local_date)))
    if state.voice_turn:
        return _voice_caller_turn(state, text, e.local_time)

    state, actions = _abort_in_flight(state)
    state = replace(
        state,
        messages=state.messages + ({"role": "user", "content": text},),
        turn_index=state.turn_index + 1,
        last_partial="",
        nudged=False,  # a fresh caller turn gets a fresh follow-through allowance
        turn_had_tool=False,
        filled=False,  # ...and a fresh allowance for one "one moment" filler
    )
    if voice.knowledge_question(text):
        language = "hi-IN" if re.search(r"[\u0900-\u097f]", text) else "en-IN"
        state, lookup = _voice_operation(replace(state, knowledge_language=language), "get_clinic_info", {
            "topic": "knowledge", "question": text[:160], "language": language,
        })
        return state, actions + [lookup]
    state, start = _next_request(state)
    # Classification runs ALONGSIDE the turn, never before it. Intent is an optimization on the
    # prompt and tool surface; making the caller wait for it would spend its entire latency
    # budget on their first impression.
    return state, actions + [start, ClassifyIntent(utterance=text)]


def _report_caller_turn(state: CallState, text: str, category: str):
    report = state.report_request
    if report and voice.FILLER.fullmatch(text):
        return state, []
    if report and report.receipt and not (reports.mentions_report(text) or reports.EXIT.fullmatch(text)):
        # Late name/date fragments can't restart intake or fall through to the booking model.
        return state, []
    state, actions = _abort_in_flight(state)
    state = replace(state, turn_index=state.turn_index + 1, filled=False, last_partial="")
    today = state.voice_turn.today if state.voice_turn else date.max
    date_input = reports.date_text(text)
    dob = voice.parse_dob(date_input, today)
    if not report:
        language = "hi" if re.search(r"[\u0900-\u097f]", text) else "en"
        third_party = reports.for_someone_else(text)
        email_pref = reports.email_preference(text) is not False
        name = reports.name_from(text, introduced=True)
        if (state.identity_verified and not third_party and state.patient_name and state.verified_dob
                and (not name or voice.normalized(name) == voice.normalized(state.patient_name))
                and (not dob or dob == state.verified_dob)):
            verified_report = reports.ReportRequest(
                category, language, state.patient_name, email_requested=email_pref
            )
            return _submit_report_request(state, actions, verified_report, state.verified_dob)
        if not name and not third_party and state.messages:
            name = next((name for entry in reversed(state.messages[-6:])
                         if entry["role"] == "user" and isinstance(entry["content"], str)
                         and (name := reports.name_from(entry["content"], introduced=True))), "")
        name = name if not third_party else ""
        report = reports.ReportRequest(category, language, name, name_needs_confirmation=bool(name and " " not in name),
                                       collected_dob=dob, email_requested=email_pref)
        if state.voice_turn:
            booking = state.voice_turn.booking
            if booking:
                booking = replace(booking, readback_id="", ready=False)
            state = replace(state, voice_turn=replace(state.voice_turn, booking=booking, goal="answer", lookup=""))
        if name and not report.name_needs_confirmation and dob:
            return _submit_report_request(state, actions, report, dob)
        return _report_reply(state, actions, report, "surname" if report.name_needs_confirmation else "dob" if report.name else "name")
    if reports.EXIT.fullmatch(text):
        return _report_reply(state, actions, report, "exit", keep=False)
    if report.receipt:
        line = {"emailed": "already_emailed", "emailed_demo": "already_emailed_demo"}.get(report.receipt, report.receipt)
        return _report_reply(state, actions, report, line)
    preference = reports.email_preference(text)
    if preference is not None:
        report = replace(report, email_requested=preference)
    corrected_name = reports.name_from(text, introduced=True)
    if not corrected_name and dob and date_input != text:
        corrected_name = reports.name_from(text)
    if not corrected_name and not dob and not voice.spoken_birth_day(text):
        corrected_name = reports.name_correction(text, report.name)
    if report.identity_attempts == 2:
        if dob:
            report = replace(report, collected_dob=dob)
        part, spelling = reports.spelled_name(text)
        spoken_name = corrected_name or spelling or (reports.name_from(text) if not dob else "")
        if spoken_name and not voice.spoken_birth_day(text) and report.collected_dob:
            if " " in spoken_name:
                name = spoken_name
            elif part == "first":
                name = spoken_name + " " + report.name.split(" ", 1)[-1]
            else:
                name = report.name.rsplit(" ", 1)[0] + " " + spoken_name
            return _submit_report_request(state, actions, replace(report, name=name), report.collected_dob)
        if dob and report.failed_identity and dob != report.failed_identity[1]:
            return _submit_report_request(state, actions, report, dob)
        return _report_reply(state, actions, report, "spell_surname")
    if corrected_name or not report.name or report.name_needs_confirmation:
        if name := corrected_name or (reports.name_from(text) if not dob and not voice.spoken_birth_day(text) else ""):
            if report.name_needs_confirmation and not corrected_name and " " not in name and name.casefold()!=report.name.casefold():
                name = f"{report.name} {name}"
            confirm_name = " " not in name
            updated = replace(report, name=name, name_needs_confirmation=confirm_name, dob_fragment="",
                              collected_dob=dob or report.collected_dob)
            if confirm_name:
                return _report_reply(state, actions, updated, "surname")
            if updated.collected_dob:
                return _submit_report_request(state, actions, updated, updated.collected_dob)
            return _report_reply(state, actions, updated, "dob")
        if dob:
            report = replace(report, collected_dob=dob)
        if report.name_needs_confirmation:
            return _report_reply(state, actions, report, "surname")
        return _report_reply(state, actions, report, "repeat_name")
    if not dob and report.dob_fragment:
        dob = voice.parse_dob(f"{report.dob_fragment} {text}", today)
    if not dob:
        if category or preference is not None:
            return _report_reply(state, actions, report, "dob")
        if day := voice.spoken_birth_day(text):
            return _report_reply(state, actions, replace(report, dob_fragment=str(day)), "dob_day_only")
        if fragment := voice.spoken_birth_day_and_month(date_input):
            return _report_reply(state, actions, replace(report, dob_fragment=fragment), "dob_year_only")
        if report.identity_attempts and (name := reports.name_from(text)):
            return _report_reply(state, actions, replace(report, name=name, dob_fragment=""), "dob")
        return _report_reply(state, actions, report, "repeat_dob")

    return _submit_report_request(state, actions, report, dob)


def _submit_report_request(state: CallState, actions: list[Action], report: reports.ReportRequest, dob: str):
    if (voice.normalized(report.name), dob) == report.failed_identity:
        if report.identity_attempts == 1:
            return _report_reply(state, actions, replace(report, identity_attempts=2), "spell_surname")
        return _report_reply(state, actions, replace(report, name="", collected_dob="", failed_identity=None,
                                                     receipt="unverified"), "unverified")
    tool_id = f"report-request-{state.turn_index}"
    state = replace(state, report_request=replace(report, pending_id=tool_id, collected_dob=dob),
                    phase=Phase.TOOL_WAIT, pending_tools=(tool_id,))
    return state, actions + [InvokeTool(tool_call_id=tool_id, name="request_report_copy", arguments={
        "name": report.name, "date_of_birth": dob, "category": report.category,
        **({"email_requested": True} if report.email_requested else {}),
    })]


def _report_reply(state: CallState, actions: list[Action], report: reports.ReportRequest, line: str, *, keep=True):
    state, speech = _commit_voice_speech(replace(state, report_request=report if keep else None),
                                        reports.LINES[report.language][line], "")
    return state, actions + speech


def _voice_operation(state: CallState, name: str, args: dict) -> tuple[CallState, InvokeTool]:
    """Run a workflow-selected tool through the normal tool executor and result history."""
    tid = f"voice-tool-{state.turn_index}"
    message = {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tid, "name": name, "input": args}],
    }
    state = replace(
        state, phase=Phase.TOOL_WAIT, messages=state.messages + (message,),
        pending_tools=(tid,), committed_tool_ids=(tid,), turn_had_tool=True,
        voice_turn=replace(state.voice_turn, operation=name) if state.voice_turn else None,
    )
    return state, InvokeTool(tool_call_id=tid, name=name, arguments=args)


def _voice_caller_turn(state: CallState, text: str, local_time: str):
    assert state.voice_turn
    turn = state.voice_turn
    booking = turn.booking
    relationship = voice.booking_patient_relationship(text)
    patient_changed = booking is not None and relationship is not None and relationship != booking.for_whom
    if patient_changed:
        # Keep the requested day, but require fresh intake and slot consent for the new patient.
        booking = voice.Booking(day=booking.day, for_whom=relationship)
    expected = voice.next_step(booking) if booking else turn.goal
    patient_status_asked = turn.patient_status_asked and not patient_changed
    preview = turn.preview
    for_whom = (relationship if relationship is not None else
                booking.for_whom if booking else preview.for_whom if preview else "")
    state, actions = _abort_in_flight(state)
    lang = "hi" if any("\u0900" <= ch <= "\u097f" for ch in text) else (
        "en" if len(text.split()) >= 3 and text.isascii() else turn.lang
    )
    turn = replace(turn, tool_count=0, lookup="", operation="", receipt="", info="", facts="",
                   clock="", repair_attempted=False, patient_status_asked=False, lang=lang, preview=None)
    state = replace(
        state, messages=state.messages + ({"role": "user", "content": text},),
        turn_index=state.turn_index + 1, last_partial="", nudged=False,
        turn_had_tool=False, filled=False,
    )

    # Side questions are normal conversation. Preserve intake while invalidating
    # a pending verbal authorization so a later "yes" cannot approve an old offer.
    if voice.clock_question(text) and local_time:
        if booking:
            booking = replace(booking, readback_id="", ready=False)
        state = replace(state, voice_turn=replace(turn, booking=booking, goal="clock", clock=local_time))
        state, start = _next_request(state)
        return state, actions + [start]

    info = "knowledge" if voice.knowledge_question(text) else voice.info_topic(text)
    side_question = bool(info) or (booking is not None and voice.SIDE_QUESTION.search(text))
    change_request = voice.EXISTING_ACTION.search(text)
    doctor_question = voice.DOCTOR_AVAILABILITY.search(text)
    doctor_date_followup = preview and preview.list_doctors and voice.availability_inquiry(text, preview)
    if not change_request and (doctor_question or doctor_date_followup):
        day = (voice.parse_day(text, turn.today) or (booking.day if booking else "")
               or (preview.day if preview else "") or turn.today.isoformat())
        scope = voice.department(text) if doctor_question else preview.department
        if booking:
            reason = booking.reason or (f"{scope} consultation" if scope else "")
            booking = replace(
                booking, day=day, department=scope, reason=reason, slots=(), selected=None,
                hold_id="", readback_id="", ready=False, suggested_slot=None, slot_clarifications=0,
            )
        state = replace(state, voice_turn=replace(
            turn, booking=booking, goal="answer", info="availability",
            preview=voice.AvailabilityPreview(day, for_whom=for_whom, list_doctors=True, department=scope),
        ))
        state, lookup = _voice_operation(state, "check_availability", {
            "date": None if day == "any" else day,
            **({"department": scope} if scope else {}),
        })
        return state, actions + [lookup]
    if not booking and not info and not change_request and voice.availability_inquiry(text, preview):
        day = voice.parse_day(text, turn.today)
        if day and day != "any":
            state = replace(state, voice_turn=replace(
                turn, goal="answer", info="availability", preview=voice.AvailabilityPreview(day, for_whom=for_whom)
            ))
            state, lookup = _voice_operation(state, "check_availability", {"date": day})
            return state, actions + [lookup]
    if side_question or change_request:
        if booking:
            booking = replace(booking, readback_id="", ready=False)
        state = replace(state, voice_turn=replace(turn, booking=booking, goal="answer", info=info))
        if info:
            args = {"topic": info}
            if info in {"hours", "providers"} and (department := voice.department(text)):
                args["department"] = department
            if info == "hours" and (day := voice.parse_day(text, turn.today)):
                args["date"] = day
            if info == "knowledge":
                args.update(question=text[:160], language="hi-IN" if turn.lang == "hi" else "en-IN")
            state, lookup = _voice_operation(state, "get_clinic_info", args)
            return state, actions + [lookup]
        if change_request:
            command = change_request.group().lower().split()[0]
            intent = (Intent.CANCEL_APPOINTMENT if command == "cancel"
                      else Intent.RESCHEDULE_APPOINTMENT if command in {"move", "change", "reschedule"}
                      else None)
            state = replace(state, intent=intent)
        state, start = _next_request(state)
        return state, actions + [start, ClassifyIntent(utterance=text)]

    if booking is None:
        if preview and preview.ready and voice.YES.fullmatch(text):
            booking = voice.Booking(day=preview.day, for_whom=for_whom, department=preview.department)
        elif voice.BOOKING.search(text):
            booking = voice.Booking(day=preview.day if preview and preview.ready else "", for_whom=for_whom,
                                    department=preview.department if preview and preview.ready else "")
            if (state.follow_up_verified and state.identity_verified and state.patient_name and state.verified_dob
                    and not for_whom and not reports.name_from(text,introduced=True)
                    and re.search(r"\b(?:my|that) (?:[a-z]+ )?follow[ -]?up\b",text,re.I)):
                reason = "Dressing follow-up" if re.search(r"\bdressing\b",text,re.I) else "Follow-up visit"
                booking = replace(booking,name=state.patient_name,dob=state.verified_dob,new_patient=False,
                                  reason=reason)
                state = replace(state,follow_up_verified=False)

    if booking is not None:
        state = replace(state, intent=Intent.SCHEDULE_APPOINTMENT)
        if booking.hold_id and booking.ready and voice.confirms_appointment(text):
            approved = replace(booking, readback_id="", ready=False)
            state = replace(state, voice_turn=replace(turn, booking=approved, goal="readback"))
            state, confirm = _voice_operation(state, "confirm_booking", {
                "hold_id": booking.hold_id, "patient_name": booking.name,
                "date_of_birth": booking.dob, "new_patient": booking.new_patient,
                "reason": booking.reason, "phone": state.caller_phone,
            })
            return state, actions + [confirm]

        if booking.hold_id and voice.NO.fullmatch(text):
            booking = replace(
                booking, hold_id="", selected=None,
                slots=tuple(slot for slot in booking.slots if slot != booking.selected),
            )
        offer_ready = booking.ready
        booking = replace(booking, readback_id="", ready=False)
        previous_department = booking.department
        booking = voice.collect(booking, text, expected, turn.today, patient_status_asked=patient_status_asked)
        step = voice.next_step(booking)
        state = replace(state, voice_turn=replace(turn, booking=booking, goal=step))

        if step == "name" and booking.department and booking.department != previous_department and turn.lang == "en":
            specialty = booking.department.lower()
            question = "What’s the patient’s full name?" if booking.for_whom else "What name should I use for the appointment?"
            state, speech = _commit_voice_speech(state, f"I can help with {specialty}. {question}", "")
            return state, actions + speech

        if step == expected == "patient_status" and patient_status_asked:
            line = ("क्या यह मरीज़ की पहली विज़िट है? आप ‘पहली बार’ या ‘पहले आ चुके हैं’ कह सकते हैं।"
                    if turn.lang == "hi" else
                    "Is this the patient’s first visit? You can say ‘first visit’ or ‘returning patient.’")
            state, speech = _commit_voice_speech(state, line, "")
            return state, actions + speech

        if step == "availability":
            state, lookup = _voice_operation(state, "check_availability", {
                "date": None if booking.day == "any" else booking.day,
                **({"department": booking.department} if booking.department else {}),
            })
            return state, actions + [lookup]

        if step == "offer" and expected == "offer":
            if booking.suggested_slot is None and voice.NO.fullmatch(text.replace(",", "")):
                booking = replace(booking, slots=(), day="", slot_clarifications=0)
                state = replace(state, voice_turn=replace(state.voice_turn, booking=booking, goal="date"))
                line = voice.HINDI_QUESTIONS["retry_date"] if turn.lang == "hi" else "What other day would work for you?"
                state, speech = _commit_voice_speech(state, line, "")
                return state, actions + speech
            selection = voice.select_slot(text, booking.slots)
            selected = selection.selected
            if offer_ready and (voice.YES.fullmatch(text) or voice.SLOT_ASSENT.fullmatch(text)):
                if booking.suggested_slot is not None:
                    selected = booking.suggested_slot
                elif len(booking.slots) == 1:
                    selected = booking.slots[0]
            if selected:
                booking = replace(booking, selected=selected, suggested_slot=None, slot_clarifications=0)
                state = replace(state, voice_turn=replace(state.voice_turn, booking=booking))
                state, hold = _voice_operation(state, "hold_slot", {"slot_id": selected.id})
                return state, actions + [hold]
            if booking.slot_clarifications >= 2:
                line = ("आपका विकल्प पक्का नहीं हो पाया। मैं आपको रिसेप्शन से जोड़ रही हूँ।" if turn.lang == "hi"
                        else "I couldn't confirm which appointment you meant. I'll get someone from the front desk to help.")
                state, transfer = _begin_transfer(state, "slot_choice_unclear", line=line)
                return state, actions + transfer
            suggestion = selection.suggestion if selection.suggestion != booking.suggested_slot else None
            goal = "slot_verify" if suggestion else "offer"
            booking = replace(booking, suggested_slot=suggestion, slot_clarifications=booking.slot_clarifications + 1)
            state = replace(state, voice_turn=replace(state.voice_turn, booking=booking, goal=goal))
            if suggestion:
                line = (f"क्या आपका मतलब {suggestion.doctor} से है?" if turn.lang == "hi"
                        else f"Did you mean the appointment with {suggestion.doctor}?")
            else:
                line = voice.slot_clarification(state.voice_turn)
            state, speech = _commit_voice_speech(state, line, "")
            return state, actions + speech

        state, speech = _voice_reply_or_request(state)
        return state, actions + speech

    state = replace(state, voice_turn=replace(turn, goal="answer"))
    state, start = _next_request(state)
    return state, actions + [start, ClassifyIntent(utterance=text)]


def _enter_emergency(state: CallState, text: str, emergency):
    """Scripted 911 hand-off. No model is consulted, now or for the rest of the call."""
    state, actions = _abort_in_flight(state)
    state, utterance_id = _open_utterance(state)
    state = replace(
        state,
        phase=Phase.EMERGENCY,
        emergency=True,
        emergency_category=emergency.category,
        intent=Intent.EMERGENCY,
        intent_confidence=1.0,
        turn_index=state.turn_index + 1,
        last_partial="",
        # The utterance is deliberately NOT appended to `messages`. There is no model on this
        # path, and keeping a crisis description out of the conversation history means it never
        # reaches a provider on a later turn either.
    )
    actions = actions + [
        Speak(
            utterance_id=utterance_id,
            text=EMERGENCY_RESPONSE,
            final=True,
            deterministic=True,
        )
    ]
    # The 911 instruction IS the hand-off line, so no second line is spoken. The transfer fires
    # when it finishes playing (_on_bot_stopped): a SIP transfer mid-sentence would cut the
    # caller off in the middle of the single most important thing this system ever says.
    state = replace(
        state,
        transfer_reason=f"emergency:{emergency.category}",
        transfer_urgent=True,
        escalated=True,
    )
    return state, actions


def _on_recording_declined(state: CallState, e: ev.RecordingDeclined):
    if state.transferring or state.phase is Phase.EMERGENCY or state.pending_tools:
        return state, []
    state, actions = _on_user_interrupted(state, ev.UserInterrupted(t=e.t))
    state, speech = _commit_voice_speech(state, "I’ve stopped saving the transcript for this call.", "")
    return state, actions + speech


def _on_user_interrupted(state: CallState, e: ev.UserInterrupted):
    """Real barge-in: drop the bot's turn and hand the floor back.

    Only meaningful while the engine holds the floor. When it does not, this is echo or a
    stray VAD trigger and must be ignored — reacting would cancel nothing and desync state.
    """
    if any(key.startswith("move-commit-") for key in state.pending_tools):
        return state, []
    if (state.voice_turn and state.voice_turn.operation == "confirm_booking") or (
        state.report_request and state.report_request.pending_id
    ):
        return state, []
    if not state.busy:
        return state, []
    state, actions = _abort_in_flight(state)
    if state.reschedule:
        state = replace(state, reschedule=replace(state.reschedule,readback_id="",ready=False))
    if state.voice_turn and state.voice_turn.booking:
        booking = replace(state.voice_turn.booking, readback_id="", ready=False)
        state = replace(state, voice_turn=replace(state.voice_turn, booking=booking))
    state = replace(state, phase=Phase.LISTENING, interruptions=state.interruptions + 1)
    return state, actions


def _on_llm_started(state: CallState, e: ev.LLMStarted):
    return state, []


def _on_llm_delta(state: CallState, e: ev.LLMTextDelta):
    """Accumulate streamed text and speak each sentence the moment it is complete."""
    if _stale(state, e.request_id) or not e.text:
        return state, []

    if state.voice_turn:
        # Raw model text is deliberately never emitted to TTS on this path.
        return replace(state, turn_text=(state.turn_text + e.text)[:voice.MAX_RAW_CHARS]), []

    buffer = state.speech_buffer + e.text
    speakable, held = _strip_thinking(buffer)
    # `utterance_id is None` is exactly "nothing spoken for this reply yet" -- no new state
    # needed to know we are at the opening of the turn.
    chunks, remainder = _split_speakable(speakable, opening=state.utterance_id is None)
    # `held` follows `remainder` in the original stream, so order is preserved. turn_text keeps
    # the raw text: it becomes the assistant message, and the model's own history should say
    # what the model actually produced.
    state = replace(
        state, turn_text=state.turn_text + e.text, speech_buffer=remainder + held
    )
    if not chunks:
        return state, []

    utterance_id = state.utterance_id
    if utterance_id is None:
        state, utterance_id = _open_utterance(state)
    return state, [Speak(utterance_id=utterance_id, text=c) for c in chunks]


# Phrases that describe a TOOL CALL in progress. A turn that ends with one of these and no
# tool_use is the failure a caller experiences as the agent freezing: it says "I'm booking you
# right now", stops, and the line goes quiet until they say "hello?".
#
# Measured live: 100 seconds and three repetitions of that exact sentence, no tool call, nothing
# booked. The prompt has told the model not to do this since that call — in the core prompt, with
# a worked WRONG/RIGHT example — and the promptfoo suite still catches it, which is the argument
# for enforcing it here rather than asking again more loudly.
#
# It fires at most once per caller turn, never on a turn that already called a tool, and never on
# a reply that ends in a question. That last guard is not cosmetic: a false positive is NOT free.
# Starting the extra request closes the live TTS context, so the sentence being spoken is cut off
# mid-word (trace 20260904T173146047919Z, t=34.0 — "let me pull up your appointment first. What's
# your full name?" was gated behind verification, so no tool was possible and the model had
# ALREADY asked for what it needed, which is exactly what _ACTION_NUDGE demands. The caller heard
# 0.8s of a 6s sentence and said "Hello?"). A reply that asks the caller something is not leaving
# them in silence -- they have something to answer.
# The verbs are a list, and a list of verbs is always one live call behind the model's
# vocabulary. 2026-09-04: a caller asked for a prescription refill, the model had
# `request_refill` in its tool set, called nothing, and said "Got it — I'll SEND a refill
# request for ibuprofen to our staff, and they'll review it and follow up with you." The
# caller hung up believing a refill was queued. Nothing was queued, and the nudge — the exact
# safety net for this — stayed silent because "send" was not in the list. "Filing/forwarding/
# passing along" is the whole shape of the non-scheduling tools (`request_refill` files a
# staff task), so those verbs were the most important ones to have and the only ones missing.
#
# Past tense is here too, and it is the worse case: "I've sent that over" with no tool call is
# not a promise the model failed to keep, it is a completed action that never happened. A turn
# whose tool actually ran is already excluded by `turn_had_tool`, so this cannot fire on a
# legitimate read-back.
_ACTION_CLAIM = re.compile(
    r"\b("
    r"i'?m (holding|booking|checking|looking|pulling|scheduling|cancel[l]?ing|moving"
    r"|sending|submitting|filing|forwarding|putting|passing|requesting|ordering|adding)"
    r"|let me (?:check|look|see|pull|find(?: you)?|book|hold|get that|send|submit|file|forward|put)"
    r"|i'?ll (check|look|see|pull|find|book|hold|send|submit|file|forward|put|pass|request"
    r"|order|add|note|let (?:them|the team|our staff|the staff) know|make sure)"
    r"|i'?(?:ve| have) (sent|submitted|filed|forwarded|booked|cancel[l]?ed|scheduled|added"
    r"|put (?:that|it|this) (?:in|through)|passed (?:that|it|this) (?:on|along))"
    r"|one moment|hold on|bear with me|give me (a|one) (second|moment)"
    r")\b",
    re.IGNORECASE,
)

_ACTION_NUDGE = (
    "[system] Your last reply told the caller you were taking an action, but you made no tool "
    "call, so nothing happened and they are listening to silence. Either make that tool call "
    "now, or — if you still need something from them first — ask them for it directly. Do not "
    "repeat the claim."
)

# What the reducer tells the model when it refuses a PHI tool. Phrased as an instruction the
# model can act on, not an error: the recovery is to ask for the date of birth, and a bare
# "denied" invites it to apologize and stall instead.
# A credential the model has not collected yet must not become an HTTP request. Live
# 2026-09-04: the caller's opening sentence named them ("My name is Nikhil, and I want to
# cancel my appointment"), so the model called `verify_identity` immediately with
# `date_of_birth: ""`. The API correctly rejected it, but a raw `Client error '422
# Unprocessable...'` is not something a model can act on gracefully — it apologized to the
# caller for a mistake they could not see ("I apologize — let me ask that differently") and
# burned a turn. Answering with the instruction instead keeps the recovery invisible.
_MISSING_DOB_RESULT = {
    "ok": False,
    "error": (
        "date_of_birth is empty — ask the caller for their date of birth, then call "
        "verify_identity again with it. Do not apologize; you have not told them anything yet."
    ),
}

# A PARTIAL date is the same class of problem as a blank one, and a worse one to send. The API
# refuses it with the identical 403 a wrong date gets (it has to: differentiating them turns
# the endpoint into a patient-enumeration oracle), so from the model's side an incomplete
# birthday and a wrong birthday are indistinguishable — and it would tell the caller their date
# of birth does not match when in fact it never asked for the year.
#
# Answering here costs no round trip and names the actual problem.
_PARTIAL_DOB_RESULT = {
    "ok": False,
    "error": (
        "date_of_birth is incomplete — you need the month, the day AND the year. Ask the "
        "caller for the missing part, then call verify_identity again. Do not tell them their "
        "date of birth did not match; it has not been checked yet."
    ),
}


def _is_full_dob(value: str) -> bool:
    """Month, day AND year — MMDDYYYY once normalized.

    Mirrors `scheduling_api.app.db.normalize_dob` + `is_full_dob`. Duplicated rather than
    imported because the agent and the API are separate services that talk over HTTP and never
    import each other (CLAUDE.md), the same reason the percentile helpers are duplicated. The
    API is the security boundary and enforces this regardless; this copy exists only so the
    caller hears a useful question instead of a refusal.

    THE ZERO-PADDING IS NOT COSMETIC, and leaving it out is how this drifted on its first test:
    "12-8-2000" is seven digits, and a bare digit count rejects a caller who gave a complete
    date in a form the agent normalizes every day. A three-part value is padded to MM DD YYYY
    exactly as the API does; anything else keeps its digits and fails the length check, which is
    the intended outcome for "1990" and "March 1990".
    """
    parts = [g for g in re.split(r"\D+", (value or "").strip()) if g]
    if len(parts) == 3:
        month, day, year = parts
        return len(f"{month.zfill(2)}{day.zfill(2)}{year.zfill(4)}") == 8
    return len("".join(parts)) == 8

_UNVERIFIED_RESULT = {
    "ok": False,
    "error": (
        "identity not verified — call verify_identity with the caller's date of birth first, "
        "then try again"
    ),
}


def _scoped_arguments(state: CallState, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Complete a caller-scoped tool call from state (Phase 13).

    The phone number comes from the SIP ANI and the date of birth from the value the API
    already matched — never from the model. Anything the model *did* put in those fields is
    overwritten rather than merged: a caller (or a transcript that happens to contain a phone
    number) must not be able to redirect a lookup at somebody else's chart.
    """
    if name not in CALLER_SCOPED_TOOLS:
        return arguments
    scoped = dict(arguments)
    scoped["phone"] = state.caller_phone

    if name == "verify_identity":
        # NOTHING is substituted here. Both fields are credentials the caller just supplied,
        # and this is the call that tests them.
        #
        # Substituting the stashed DOB here was a live bug: the model called verify_identity
        # after collecting only the name, filling the required date field with the literal
        # string "placeholder". That stashed "placeholder" as the DOB-under-test, and the next
        # attempt — with the caller's real, correctly-transcribed date — had it substituted
        # straight back in. Every retry for the rest of the call re-sent "placeholder" and was
        # refused, so a caller with a valid appointment could never get in.
        return scoped

    if name == "confirm_booking" and state.active_hold_id:
        # See CallState.active_hold_id: the engine remembers the token, the model does not
        # retype it. Overwrite rather than merge, exactly like phone and date_of_birth — a
        # value the model got wrong is not more trustworthy than the one the API just issued.
        scoped["hold_id"] = state.active_hold_id

    if name != "confirm_booking":
        # confirm_booking collects the DOB from the caller as intake for a NEW appointment,
        # so the model's value is the right one there; everywhere else it is the verified one.
        scoped["date_of_birth"] = state.verified_dob or arguments.get("date_of_birth", "")
    if state.patient_name:
        # Afterwards it is settled, and re-sending it is what lets a caller with a withheld or
        # unknown number stay verified across the rest of the call.
        scoped["name"] = state.patient_name
    return scoped


def _on_tool_use(state: CallState, e: ev.LLMToolUse):
    if _stale(state, e.request_id):
        return state, []
    block = {
        "type": "tool_use",
        "id": e.tool_call_id,
        "name": e.name,
        "input": dict(e.arguments),
    }

    if state.voice_turn:
        turn = state.voice_turn
        refused = (turn.goal != "answer" or turn.tool_count >= 1
                   or e.name in {"hold_slot", "confirm_booking"})
        state = replace(state, voice_turn=replace(turn, tool_count=turn.tool_count + 1))
        if refused:
            return replace(
                state, turn_tool_uses=state.turn_tool_uses + (block,), turn_had_tool=True,
                tool_results=state.tool_results + (
                    _tool_result_block(e.tool_call_id, {"ok": False, "error": "workflow or turn tool limit"}),
                ),
            ), []

    # THE GATE. A tool that discloses or changes an existing patient's record does not become
    # an HTTP request until this caller has matched a date of birth on file. The refusal is
    # synthesized here, so the tool never runs at all — there is no request to intercept, no
    # response to leak, and the whole decision is visible in a replayed trace.
    # Same mechanism as the gate below, one step earlier: synthesize the answer rather than
    # spend a round trip discovering the argument was blank.
    if e.name == "verify_identity":
        submitted_dob = str(e.arguments.get("date_of_birth") or "").strip()
        if not submitted_dob or not _is_full_dob(submitted_dob):
            state = replace(
                state,
                turn_tool_uses=state.turn_tool_uses + (block,),
                turn_had_tool=True,
                tool_results=state.tool_results + (_tool_result_block(
                    e.tool_call_id,
                    _MISSING_DOB_RESULT if not submitted_dob else _PARTIAL_DOB_RESULT,
                ),),
            )
            return state, []

    if e.name == "request_report_copy" or (e.name in VERIFICATION_REQUIRED_TOOLS and not state.identity_verified):
        state = replace(
            state,
            turn_tool_uses=state.turn_tool_uses + (block,),
            turn_had_tool=True,
            tool_results=state.tool_results
            + (_tool_result_block(e.tool_call_id, _UNVERIFIED_RESULT),),
        )
        return state, []

    arguments = _scoped_arguments(state, e.name, dict(e.arguments))

    # Stash the date of birth being submitted, TAGGED WITH THIS CALL. Nothing is promoted here:
    # only the API can say a date matched, so this is inert until a ToolCompleted says so.
    #
    # It used to stash into `verified_dob` directly, and only while unverified — an
    # anti-tampering rule that stopped a later attempt from overwriting a matched DOB. The rule
    # was right and the mechanism was wrong: a SUCCESSFUL second verification still updated
    # `patient_name` (that happens on the result), so the two fields ended up describing
    # different people. On a shared handset that is a cross-person disclosure. Measured: verify
    # as Joe, then verify as Nick, and the engine reports the caller as Nick while every PHI
    # call still carries Joe's date of birth and reads Joe's chart.
    #
    # Keying by tool_call_id keeps the protection (a FAILED attempt promotes nothing) without
    # the inconsistency (a SUCCEEDED one promotes name and date together).
    submitted = state.submitted_dobs
    if e.name == "verify_identity":
        submitted = submitted + (
            (e.tool_call_id, str(arguments.get("date_of_birth") or "")),
        )

    state = replace(
        state,
        turn_tool_uses=state.turn_tool_uses + (block,),
        turn_had_tool=True,
        pending_tools=state.pending_tools + (e.tool_call_id,),
        submitted_dobs=submitted,
    )
    return state, [InvokeTool(tool_call_id=e.tool_call_id, name=e.name, arguments=arguments)]


def _voice_speak(state: CallState, raw: str, finish_reason: str = ""):
    assert state.voice_turn
    return _commit_voice_speech(state, *voice.approved_speech(raw, state.voice_turn, finish_reason))


def _has_grounded_voice_reply(state: CallState) -> bool:
    turn = state.voice_turn
    return bool(turn and (turn.goal != "answer" or turn.lookup))


def _voice_reply_or_request(state: CallState):
    if "llm" in state.degraded and _has_grounded_voice_reply(state):
        return _voice_speak(state, "")
    state, start = _next_request(state)
    return state, [start]


def _commit_voice_speech(state: CallState, text: str, reason: str):
    turn = state.voice_turn
    state, utterance_id = _open_utterance(state)
    if turn and turn.booking and (
        turn.goal in ("readback", "slot_verify") or (turn.goal == "offer" and len(turn.booking.slots) == 1)
    ):
        turn = replace(turn, booking=replace(turn.booking, readback_id=utterance_id, ready=False))
    state = replace(
        state, voice_turn=turn, phase=Phase.SPEAKING,
        messages=state.messages + ({"role": "assistant", "content": text},),
    )
    return state, [Speak(utterance_id=utterance_id, text=text, final=True, guard_reason=reason)]


def _voice_llm_completed(state: CallState, e: ev.LLMCompleted):
    assert state.voice_turn
    raw = state.turn_text or e.text[:voice.MAX_RAW_CHARS]
    blocks = state.turn_tool_uses
    ids = tuple(b["id"] for b in blocks)
    state = replace(
        state, llm_failures=0, request_id=None, turn_text="", speech_buffer="", turn_tool_uses=(),
        committed_tool_ids=state.committed_tool_ids + ids,
    )
    if blocks:
        state = replace(state, messages=state.messages + ({"role": "assistant", "content": list(blocks)},))
    if state.pending_tools:
        return replace(state, phase=Phase.TOOL_WAIT), []
    if state.tool_results:
        results = _ordered_results(state, {})
        state = replace(
            state, messages=state.messages + ({"role": "user", "content": results},),
            tool_results=(), committed_tool_ids=(),
        )
        # Refused or redundant tools do not get another model turn.
        return _voice_speak(state, "")
    turn = state.voice_turn
    text, reason = voice.approved_speech(raw, turn, e.finish_reason)
    if voice.needs_repair(raw, text, turn):
        state, repair = _next_request(replace(state, voice_turn=replace(turn, repair_attempted=True)))
        return state, [repair]
    return _commit_voice_speech(state, text, reason)


def _on_llm_completed(state: CallState, e: ev.LLMCompleted):
    """The stream ended: commit the assistant message and flush the tail of the speech buffer."""
    if _stale(state, e.request_id):
        return state, []
    if state.voice_turn:
        return _voice_llm_completed(state, e)

    actions: list[Action] = []
    blocks: list[dict[str, Any]] = []
    spoken = state.turn_text  # captured before the reset below clears it
    if state.turn_text.strip():
        blocks.append(_text_block(state.turn_text))
    blocks.extend(state.turn_tool_uses)

    messages = state.messages
    if blocks:
        messages = messages + ({"role": "assistant", "content": blocks},)

    # Close the TTS context. Even with an empty tail this has to be sent so the adapter knows
    # no more text is coming and can flush; otherwise the last sentence sits in Cartesia's
    # buffer waiting for a continuation that never arrives.
    utterance_id = state.utterance_id
    # An unclosed <thinking> block at the end of a turn is dropped, not spoken.
    tail = _strip_thinking(state.speech_buffer)[0].strip()
    if tail and utterance_id is None:
        state, utterance_id = _open_utterance(state)
    if utterance_id is not None:
        actions.append(Speak(utterance_id=utterance_id, text=tail, final=True))

    committed = tuple(b["id"] for b in state.turn_tool_uses)
    state = replace(
        state,
        # A completed request clears the streak: the ladder asks "is this call failing
        # repeatedly", not "has anything ever failed on it".
        llm_failures=0,
        messages=messages,
        request_id=None,
        turn_text="",
        speech_buffer="",
        turn_tool_uses=(),
        committed_tool_ids=state.committed_tool_ids + committed,
    )

    if state.pending_tools:
        return replace(state, phase=Phase.TOOL_WAIT), actions

    reply = spoken or e.text or ""
    if (
        not committed
        and not state.turn_had_tool
        and not state.nudged
        and not reply.rstrip().endswith("?")
        and _has_tools(state.intent)
        and _ACTION_CLAIM.search(reply)
    ):
        # Announced an action, took none. Give the model exactly one chance to follow through
        # before the caller is left waiting on a promise nothing is going to keep.
        state = replace(
            state,
            nudged=True,
            messages=state.messages + ({"role": "user", "content": _ACTION_NUDGE},),
        )
        state, start = _next_request(state)
        return state, actions + [start]

    if state.tool_results:
        # Every tool this turn was refused by the gate above, so no ToolCompleted will ever
        # arrive to drain the turn. Send the refusals back now; without this the call stalls
        # in silence with an assistant tool_use that has no matching result.
        state, start = _flush_tool_results(state)
        return state, actions + [start]
    if utterance_id is not None:
        return replace(state, phase=Phase.SPEAKING), actions
    return replace(state, phase=Phase.LISTENING), actions


def _has_tools(intent: Intent | None) -> bool:
    """Whether this intent has any tool the model could have called.

    Phase 15. The follow-through nudge asks "you announced an action — why did you not call a
    tool?", and on a tool-less intent the answer is "because there is none", every time. On
    SPEAK_TO_HUMAN it produced the worst version of that: the model correctly said "I'm passing
    you to a staff member", got nudged, and talked itself out of it — "I don't have the ability
    to transfer calls" — which as of this phase is also FALSE. The hand-off is performed by the
    engine, not by a tool, so there is nothing here for a nudge to fix.
    """
    return intent is None or intent in HANDLED_INTENTS


def _on_llm_failed(state: CallState, e: ev.LLMFailed):
    """Speak a scripted apology rather than leaving the caller in dead air."""
    if _stale(state, e.request_id):
        return state, []

    degraded = state.degraded if "llm" in state.degraded else state.degraded + ("llm",)
    failures = state.llm_failures + 1
    state = replace(state, degraded=degraded, llm_failures=failures)

    if _has_grounded_voice_reply(state):
        state, actions = _abort_in_flight(state)
        state, speech = _voice_speak(state, "")
        return state, actions + speech

    if failures >= _FAILURES_BEFORE_TRANSFER:
        # The scripted apology asks the caller to repeat themselves. Asking twice, when the
        # model is what failed both times, is how a caller ends up saying the same sentence
        # four times to a system that was never going to answer.
        return _begin_transfer(state, "llm_unavailable")

    state, actions = _abort_in_flight(state)
    state, utterance_id = _open_utterance(state)
    state = replace(state, phase=Phase.SPEAKING)
    return state, actions + [
        Speak(utterance_id=utterance_id, text=SYSTEM_ERROR_LINE, final=True, deterministic=True)
    ]


def _voice_tool_result(turn: voice.VoiceTurn, event: ev.ToolCompleted) -> voice.VoiceTurn:
    if turn.preview is not None and turn.operation == event.name == "check_availability":
        count = event.result.get("count")
        if not event.ok or type(count) is not int or count < 0:
            return replace(turn, operation="", lookup="missing")
        if turn.preview.list_doctors:
            rows = event.result.get("slots", [])
            if not isinstance(rows, list):
                return replace(turn, operation="", lookup="missing")
            scope = turn.preview.department.casefold()
            doctors = {}
            for row in rows:
                if not isinstance(row, dict) or (scope and str(row.get("specialty", "")).casefold() != scope):
                    continue
                if slot := voice.option(row):
                    doctors.setdefault(slot.doctor, slot)
            if count > 0 and not doctors and not scope:
                return replace(turn, operation="", lookup="missing")
            turn = replace(turn, operation="", lookup="found", preview=replace(turn.preview, has_slots=bool(doctors)))
            if doctors and turn.booking and voice.next_step(turn.booking) == "availability":
                turn = replace(turn, goal="offer", booking=replace(turn.booking, slots=tuple(doctors.values())[:2]))
            return replace(turn, facts=voice.doctor_availability_answer(turn, tuple(doctors)))
        return replace(
            turn, operation="", lookup="found", facts=voice.availability_answer(turn, count > 0),
            preview=replace(turn.preview, has_slots=count > 0),
        )
    if event.name == "get_clinic_info":
        facts = event.result.get("content") if event.ok else None
        return replace(
            turn, operation="", lookup="found" if facts else "missing",
            info=str(event.result.get("topic") or turn.info), facts=voice.clean_unicode(facts) if isinstance(facts, str) else "",
        )
    booking = turn.booking
    if not booking or turn.operation != event.name:
        return turn
    turn = replace(turn, operation="")
    if event.name == "check_availability":
        available = event.result.get("slots", []) if event.ok else []
        if booking.department:
            available = [slot for slot in available if str(slot.get("specialty", "")).casefold() == booking.department.casefold()]
        slots = tuple(
            item for item in (voice.option(s) for s in available) if item
        )[:2]
        booking = replace(booking, slots=slots, selected=None, hold_id="", ready=False,
                          day=booking.day if slots else "", suggested_slot=None, slot_clarifications=0)
        if not event.ok:
            return replace(turn, booking=booking, goal="retry_date", lookup="missing", info="availability")
        return replace(turn, booking=booking, goal="offer" if slots else "retry_date")
    if event.name == "hold_slot":
        hold = str(event.result.get("hold_id") or "") if event.ok else ""
        if not hold:
            booking = replace(booking, slots=tuple(s for s in booking.slots if s != booking.selected), selected=None,
                              hold_id="", ready=False)
            return replace(turn, booking=booking, goal="offer" if booking.slots else "retry_date")
        return replace(turn, booking=replace(booking, hold_id=hold, ready=False), goal="readback")
    if event.name == "confirm_booking":
        reference = str(event.result.get("confirmation_id") or "")
        if event.ok and reference:
            return replace(turn, goal="confirmed", receipt=reference, booking=None)
        if event.http_status == 403:
            return replace(turn, goal="unverified", booking=replace(
                booking, name="", candidate_name="", hold_id="", selected=None, slots=(), ready=False
            ))
        if event.http_status == 409:
            return replace(turn, goal="retry_date", booking=replace(
                booking, hold_id="", selected=None, slots=(), day="", ready=False
            ))
        return replace(turn, goal="booking_unknown" if event.http_status is None or event.http_status >= 500
                       else "booking_failed", booking=None)
    return turn


def _on_tool_completed(state: CallState, e: ev.ToolCompleted):
    """Record a tool result; when the last one lands, send them all back to the model."""
    if e.tool_call_id not in state.pending_tools:
        return state, []  # stale result from a turn the caller already interrupted

    if e.name=="verify_identity" and e.tool_call_id.startswith("follow-up-identity-"):
        dob = next((value for key,value in state.submitted_dobs if key==e.tool_call_id),"")
        state = replace(state,pending_tools=(),submitted_dobs=())
        name = e.result.get("name")
        if e.ok and name and dob:
            note = voice.knowledge_answer(e.result.get("follow_up_note"),"en-IN")
            if not e.result.get("follow_up_note"):
                note = "I don’t see an approved follow-up note on file. I can help you reach the front desk."
            state = replace(state,follow_up_name=None,follow_up_dob="",follow_up_attempts=0,follow_up_verified=True,
                            identity_verified=True,patient_name=name,verified_dob=dob)
            if state.record_lookup_mode in {"booking", "resend", "reschedule"}:
                return _fetch_confirmed_booking(state, [])
            return _commit_voice_speech(state,note,"")
        if e.http_status in {400,403,404} and state.follow_up_attempts==0:
            state = replace(state,follow_up_attempts=1)
            return _commit_voice_speech(state,"I couldn’t match those details. Could you correct the name or date of birth on the record?","")
        state = replace(state,follow_up_name=None,follow_up_dob="",follow_up_attempts=0,record_lookup_mode="",booking_lookup_day="")
        return _commit_voice_speech(state,"I couldn’t verify the record. The front desk can help.","")

    if e.name == "list_appointments" and e.tool_call_id.startswith("booking-read-"):
        mode, day, shown = state.record_lookup_mode, state.booking_lookup_day, state.booking_reply_ref
        state = replace(state, pending_tools=(), record_lookup_mode="", booking_lookup_day="", booking_reply_ref="")
        if not e.ok:
            return _commit_voice_speech(state, "I couldn’t check your booking right now. The front desk can help.", "")
        appointments = e.result.get("appointments", [])
        if mode == "reschedule":
            choices = tuple(voice.AppointmentToMove(a["confirmation_id"],slot,str(a["start_time"])[:10])
                            for a in appointments if a.get("confirmation_id") and a.get("start_time")
                            and (slot:=voice.option(a)))
            if not choices:
                return _commit_voice_speech(state,"I don’t see an upcoming appointment to move.","")
            appointment = next((a for a in choices if a.reference==shown),None)
            if appointment is None and len(choices)==1:
                appointment=choices[0]
            state = replace(state,reschedule=voice.Reschedule(choices,appointment),intent=Intent.RESCHEDULE_APPOINTMENT)
            if appointment:
                return _reschedule_availability(state,day or appointment.day)
            options = " or ".join(f"{a.current.when} with {a.current.doctor}" for a in choices[:2])
            return _commit_voice_speech(state,f"Which appointment should I move? I see {options}.","")
        candidates = [a for a in appointments if a.get("confirmation_id") and a.get("provider_name") and a.get("display_time")
                      and (not day or str(a.get("start_time", ""))[:10] == day)]
        if mode == "resend" and shown and not day:
            candidates = [a for a in candidates if a["confirmation_id"] == shown]
        if not candidates:
            text = "I don’t see a confirmed appointment for that day." if day else "I don’t see an upcoming confirmed appointment."
            return _commit_voice_speech(state, text, "")
        booking = candidates[0]
        reference = booking["confirmation_id"]
        if mode == "resend":
            key = f"booking-resend-{state.turn_index}"
            state = replace(state, phase=Phase.TOOL_WAIT, pending_tools=(key,), booking_reply_ref=reference)
            return state, [InvokeTool(tool_call_id=key, name="resend_confirmation", arguments={
                "confirmation_id": reference, "name": state.patient_name, "date_of_birth": state.verified_dob,
            })]
        spoken = f"Your next appointment is {booking['display_time']} IST with {booking['provider_name']}."
        return _commit_voice_speech(replace(state,booking_reply_ref=reference), spoken, "")

    if state.reschedule and e.tool_call_id.startswith("move-availability-") and e.name=="check_availability":
        change=state.reschedule
        assert change.appointment
        slots=tuple(slot for data in e.result.get("slots",[]) if (slot:=voice.option(data))
                    and slot.doctor==change.appointment.current.doctor) if e.ok else ()
        state=replace(state,pending_tools=(),reschedule=replace(change,slots=slots))
        if slots:
            options=" or ".join(slot.when+" IST" for slot in slots[:2])
            return _commit_voice_speech(state,f"I have {options} with {change.appointment.current.doctor}. What time works for you?","")
        line="I don’t see an open slot that day. Which other day works for you?" if e.ok else "I couldn’t check availability. What day should I try again?"
        return _commit_voice_speech(state,line,"")

    if state.reschedule and e.tool_call_id.startswith("move-commit-") and e.name=="reschedule_appointment":
        reference=e.result.get("confirmation_id")
        when=e.result.get("display_time")
        doctor=e.result.get("provider_name")
        state=replace(state,pending_tools=(),reschedule=None)
        if e.ok and reference and when and doctor:
            return _commit_voice_speech(replace(state,booking_reply_ref=reference),
                f"I moved your appointment to {when} IST with {doctor}. Your reference is {reference}.","")
        return _commit_voice_speech(state,"I couldn’t confirm the move. Please check your booking before trying again.","")

    if e.name == "resend_confirmation" and e.tool_call_id.startswith("booking-resend-"):
        state = replace(state, pending_tools=())
        text = {
            "queued": "I’ve queued the confirmation for the verified email on file.",
            "already_sent": "The confirmation was already sent to the verified email on file.",
        }.get(e.result.get("status") if e.ok else "", "I couldn’t send the confirmation. The front desk can help.")
        return _commit_voice_speech(state, text, "")

    report = state.report_request
    if e.name == "request_report_copy" and report and report.pending_id == e.tool_call_id:
        state = replace(state, pending_tools=())
        if e.ok and e.result.get("status") == "queued" and e.result.get("reference"):
            line = {
                "accepted": "emailed", "already_accepted": "already_emailed", "review": "email_review",
                "attachment_accepted": "emailed_demo", "already_attachment_accepted": "already_emailed_demo",
            }.get(e.result.get("email_status"), "queued")
            return _report_reply(state, [], replace(report, name="", dob_fragment="", collected_dob="",
                                                    failed_identity=None, pending_id="", receipt=line), line)
        if e.http_status == 403 and report.identity_attempts == 0:
            return _report_reply(state, [], replace(report, identity_attempts=1, dob_fragment="",
                                                    pending_id="", failed_identity=(voice.normalized(report.name),
                                                                                  report.collected_dob)), "retry")
        if e.http_status == 403 and report.identity_attempts == 1:
            return _report_reply(state, [], replace(report, identity_attempts=2, dob_fragment="", pending_id="",
                                                    failed_identity=(voice.normalized(report.name), report.collected_dob)), "spell_surname")
        line = "unverified" if e.http_status == 403 else "unavailable"
        return _report_reply(state, [], replace(report, name="", dob_fragment="", collected_dob="", failed_identity=None,
                                                pending_id="", receipt=line), line)

    booked = state.booked or (e.name == "confirm_booking" and e.ok)

    # Track the live hold so `_scoped_arguments` can re-send it verbatim. A successful confirm
    # spends it; a failed one does not, so the model can retry the same hold rather than
    # re-holding a slot it already owns.
    active_hold_id = state.active_hold_id
    if e.name == "hold_slot" and e.ok:
        active_hold_id = str(e.result.get("hold_id") or "")
    elif e.name == "confirm_booking" and e.ok:
        active_hold_id = ""

    # The gate opens HERE and nowhere else: only the API can say a date of birth matched, and
    # the DOB it matched is kept so every later PHI call re-sends it for server-side re-checks.
    # `verified_dob` never leaves this process and is not written to the trace or the logs.
    verified = state.identity_verified
    verified_dob = state.verified_dob
    patient_name = state.patient_name
    submitted_dobs = tuple(pair for pair in state.submitted_dobs if pair[0] != e.tool_call_id)
    if e.name == "verify_identity" and e.ok:
        # Promote the name and the date of birth from the SAME call — the one the API just
        # accepted. The API does not echo a DOB back (nothing should return the verification
        # secret), so it comes from what was submitted with this tool_call_id.
        #
        # Both together or neither: a caller on a shared handset may legitimately verify as a
        # second person mid-call, and when they do, every later PHI call must read that
        # person's chart, not the previous one's. A FAILED attempt still promotes nothing.
        verified = True
        patient_name = str(e.result.get("name") or "")
        matched = next((dob for tid, dob in state.submitted_dobs if tid == e.tool_call_id), "")
        if matched:
            verified_dob = matched
    # An empty availability window is the escalation trigger (a later successful booking
    # overrides it — see CallState.outcome).
    escalated = state.escalated or (
        e.name == "check_availability" and e.ok and e.result.get("count") == 0
        and not (state.voice_turn and state.voice_turn.preview)
    )

    # Phase 15. Only a tool the system could not SERVE counts toward the ladder: no status at
    # all (a timeout or a refused connection) or a 5xx. A 403, a 404 and a 409 are answers —
    # a wrong date of birth, a cancelled appointment, a slot someone else just took — and the
    # model handles every one of them in dialogue. Counting them would transfer a caller to a
    # human for mistyping their birthday twice.
    unserved = not e.ok and (e.http_status is None or e.http_status >= 500)
    tool_failures = state.tool_failures + 1 if unserved else 0

    pending = tuple(t for t in state.pending_tools if t != e.tool_call_id)
    turn = _voice_tool_result(state.voice_turn, e) if state.voice_turn else None
    result = e.result
    if turn and e.ok and e.name == "check_availability":
        if turn.preview:
            # An availability preview answers whether the day has openings. Names and times
            # from that preview must not leak into the later identity questions.
            result = {"ok": True, "date": turn.preview.day, "has_openings": turn.preview.has_slots}
        elif turn.booking and state.voice_turn.operation == e.name:
            offers = {slot.id for slot in turn.booking.slots}
            slots = [slot for slot in e.result.get("slots", []) if slot.get("slot_id") in offers]
            result = {**e.result, "count": len(slots), "slots": slots}
    state = replace(
        state,
        pending_tools=pending,
        tool_results=state.tool_results + (_tool_result_block(e.tool_call_id, result),),
        booked=booked,
        escalated=escalated,
        identity_verified=verified,
        verified_dob=verified_dob,
        patient_name=patient_name,
        submitted_dobs=submitted_dobs,
        active_hold_id=active_hold_id,
        tool_failures=tool_failures,
        voice_turn=turn,
    )
    if pending:
        return state, []

    if tool_failures >= _FAILURES_BEFORE_TRANSFER:
        # The scheduling system is not answering. Letting the model apologize a third time and
        # ask the caller to try again is how a call ends in "abandoned" with nothing booked and
        # nobody told.
        return _begin_transfer(state, "scheduling_unavailable")

    turn = state.voice_turn
    if e.name == "get_clinic_info" and (state.knowledge_language or (turn and turn.info == "knowledge")):
        lang = state.knowledge_language or f"{turn.lang}-IN"
        facts = e.result.get("content") if e.ok and e.result.get("source") else None
        # This answer is consumed by the voice layer. Leave uploaded text out of later model turns.
        messages = state.messages
        if messages and isinstance(messages[-1]["content"], list):
            messages = messages[:-1]
        turn = replace(turn, facts="") if turn else None
        state = replace(state, knowledge_language="", voice_turn=turn, messages=messages,
                        tool_results=(), committed_tool_ids=())
        updated, speech = _commit_voice_speech(state, voice.knowledge_answer(facts, lang),
                                               "" if facts else "missing_source")
        return replace(updated, messages=messages), speech
    if turn and turn.preview:
        state = _remember_tool_results(state)
        return _commit_voice_speech(state, turn.facts or voice.fallback(turn),
                                    "" if turn.facts else "missing_source")
    if turn and turn.goal == "retry_date" and e.name == "check_availability":
        return _commit_voice_speech(_remember_tool_results(state), voice.fallback(turn),
                                    "missing_source" if turn.lookup == "missing" else "")

    if "llm" in state.degraded and _has_grounded_voice_reply(state):
        return _voice_speak(_remember_tool_results(state), "")

    state, start = _flush_tool_results(state)
    return state, [start]


def _remember_tool_results(state: CallState) -> CallState:
    return replace(
        state,
        messages=state.messages + ({"role": "user", "content": _ordered_results(state, {})},),
        tool_results=(),
        committed_tool_ids=(),
    )


def _flush_tool_results(state: CallState) -> tuple[CallState, StartLLM]:
    """Hand every completed tool result back to the model and start the follow-up request."""
    return _next_request(_remember_tool_results(state))


def _on_bot_started(state: CallState, e: ev.BotStartedSpeaking):
    phase = state.phase if state.phase in (Phase.GREETING, Phase.TOOL_WAIT) else Phase.SPEAKING
    return replace(state, bot_speaking=True, phase=phase), []


def _on_bot_stopped(state: CallState, e: ev.BotStoppedSpeaking):
    """Playback ended. Hand the floor back unless work is still in flight.

    TOOL_WAIT and THINKING deliberately survive this: the model can speak a sentence and then
    call a tool, and treating the end of that sentence as the end of the turn would let a
    stray transcript cancel a booking that is mid-commit.
    """
    had_audio = state.bot_speaking and e.utterance_id == state.utterance_id
    state = replace(state, bot_speaking=False)
    if state.reschedule and had_audio and e.completed and e.utterance_id==state.reschedule.readback_id:
        state = replace(state,reschedule=replace(state.reschedule,ready=True))
    turn = state.voice_turn
    if turn and turn.preview and turn.preview.has_slots and had_audio and e.completed:
        state = replace(state, voice_turn=replace(turn, preview=replace(turn.preview, ready=True)))
    if turn and turn.booking and had_audio and e.completed:
        if turn.goal == "patient_status":
            state = replace(state, voice_turn=replace(turn, patient_status_asked=True))
        elif e.utterance_id == turn.booking.readback_id:
            state = replace(state, voice_turn=replace(turn, booking=replace(turn.booking, ready=True)))

    # Phase 15. The hand-off line has now actually been heard, so the transfer can go. Doing it
    # any earlier cuts the caller off mid-sentence — on the emergency path, mid-911-instruction.
    if state.transferring and not state.transfer_fired:
        return _fire_transfer(state, [])

    # The caller said goodbye and the agent has now finished saying it back. Waiting for
    # playback to drain rather than ending on the farewell itself is the whole point: it is
    # what lets the caller actually hear "take care" before the line goes.
    if state.closing and state.phase not in (Phase.THINKING, Phase.TOOL_WAIT):
        return replace(state, phase=Phase.CLOSED, caller_present=False), [
            EndCall(reason="conversation_complete")
        ]
    if state.phase in (Phase.GREETING, Phase.SPEAKING):
        state = replace(state, phase=Phase.LISTENING, utterance_id=None)
    return state, []


def _on_intent_classified(state: CallState, e: ev.IntentClassified):
    """Record the classified intent, and re-plan only when it changes the tool surface.

    Re-planning cancels an in-flight request and pays its latency again, so it is gated on a
    change that actually matters: switching between a flow that can call the scheduling tools
    and one that cannot. A confidence nudge, or a move between two hand-off intents, changes
    nothing the caller would notice and is not worth the restart.
    """
    try:
        intent = Intent(e.intent)
    except ValueError:
        return state, []  # unknown value from a model that ignored the enum

    previous = state.intent
    # Sticky: an established intent is only replaced by a confident, genuinely different one.
    # Without this, mid-booking slot-fill answers classify as `unknown` in isolation and strip
    # the scheduling tools from the next request — see intents.resolve_intent.
    resolved = resolve_intent(previous, intent, e.confidence)
    state = replace(
        state,
        intent=resolved,
        intent_confidence=e.confidence,
        # We are awaiting clarification exactly when we still do not know what the caller
        # wants — which, once an intent is established, is never.
        awaiting_clarification=resolved is None or resolved is Intent.UNKNOWN,
    )
    intent = resolved

    # A caller asking for a person is an escalation, not a topic. It used to be nothing but a
    # prompt fragment: the model said it would pass them to staff, and the engine recorded
    # neither the request nor the outcome — so a call that ended in "I want a human" was
    # indistinguishable from one that simply stopped. TransferToHuman marks the call escalated
    # and carries the reason into the Phase-15 warm handoff.
    if intent is Intent.SPEAK_TO_HUMAN and previous is not Intent.SPEAK_TO_HUMAN:
        # Phase 15: this is now a real hand-off rather than a marker. The in-flight model turn
        # is abandoned on purpose — a caller who has asked for a person does not want to hear
        # the agent finish its sentence first.
        return _begin_transfer(state, "caller_requested_human")

    if state.voice_turn:
        return state, []  # The accepted voice turn never restarts after classification.
    if state.phase is not Phase.THINKING or state.request_id is None:
        return state, []  # nothing in flight; it scopes the next request
    if _tool_surface(previous) == _tool_surface(intent):
        return state, []

    state, actions = _abort_in_flight(state)
    state, start = _next_request(state)
    return state, actions + [start]


def _tool_surface(intent: Intent | None) -> bool:
    """Whether this intent gets the scheduling tools. The only difference worth re-planning for."""
    return intent is None or intent is Intent.SCHEDULE_APPOINTMENT


def _on_intent_failed(state: CallState, e: ev.IntentClassificationFailed):
    """Classification is an optimization, not a dependency — the turn already ran without it."""
    return state, []


def _on_model_routed(state: CallState, e: ev.ModelRouted):
    """Emitted by the adapter for trace visibility; the decision was already made."""
    return state, []


def _on_tool_slow(state: CallState, e: ev.ToolSlow):
    """A tool is taking long enough that the caller is sitting in silence — say something.

    Three guards, all of them load-bearing:

    * only while tools are actually in flight (a result that landed a millisecond before this
      event must not produce a filler for work that is already done);
    * only when the agent is not already speaking, or the filler talks over the sentence that
      preceded the tool call;
    * once per caller turn, because two "one moment"s in a row is worse than the silence.
    """
    if state.phase is not Phase.TOOL_WAIT or e.tool_call_id not in state.pending_tools:
        return state, []
    if state.voice_turn or state.filled or state.bot_speaking:
        return state, []
    state, utterance_id = _open_utterance(state)
    return replace(state, filled=True), [
        Speak(utterance_id=utterance_id, text=TOOL_FILLER_LINE, final=True, deterministic=True)
    ]


def _on_provider_degraded(state: CallState, e: ev.ProviderDegraded):
    """Record the provider, and hand off when one of them is not coming back.

    ``fatal`` means the adapter has exhausted its reconnects. A call with no STT cannot hear
    the caller and a call with no TTS cannot answer them; either way there is nothing left for
    the agent to do that a person would not do better, and the alternative is a caller talking
    into a line that will never respond.
    """
    if e.provider not in state.degraded:
        state = replace(state, degraded=state.degraded + (e.provider,))
    if not e.fatal:
        return state, []
    # With TTS gone there is no way to speak the hand-off line, so the transfer goes straight
    # out. With STT gone the caller can still HEAR, so they get told what is happening.
    return _begin_transfer(
        state,
        f"{e.provider}_unavailable",
        line=None if e.provider == "tts" else HANDOFF_LINE,
    )


def _on_provider_recovered(state: CallState, e: ev.ProviderRecovered):
    """A provider is serving again — stop treating the rest of the call as degraded.

    Without this, `degraded` only ever grew: one dropped socket at turn two downgraded the
    model tier for the remaining twenty turns of a call that had been healthy since turn three.
    """
    if e.provider not in state.degraded:
        return state, []
    return replace(state, degraded=tuple(p for p in state.degraded if p != e.provider)), []


def _on_transfer_failed(state: CallState, e: ev.TransferFailed):
    """Nobody to transfer to. Say so, promise the callback, and end the call cleanly.

    The promise is one the clinic can keep: the escalation is in the trace and the metrics with
    the caller's number, which is the whole reason this is a spoken line and not a silent
    hangup.
    """
    if state.emergency:
        # The caller has already been told to hang up and call 911. "Someone will call you back
        # as soon as they can" is the wrong thing to say to them and the wrong thing to have
        # them wait for. The line closes instead.
        return replace(state, phase=Phase.CLOSED, caller_present=False), [
            EndCall(reason="emergency_handoff")
        ]

    state, utterance_id = _open_utterance(state)
    return replace(state, closing=True, phase=Phase.SPEAKING), [
        Speak(
            utterance_id=utterance_id,
            text=("I couldn’t reach a staff member on this call. Please contact the hospital front desk."
                  if e.reason == "web_staff_unavailable" else HANDOFF_UNAVAILABLE_LINE),
            final=True,
            deterministic=True,
        )
    ]


def _on_hangup(state: CallState, e: ev.Hangup):
    state, actions = _abort_in_flight(state)
    return replace(state, phase=Phase.CLOSED, caller_present=False), actions + [
        EndCall(reason=e.reason)
    ]


_HANDLERS = {
    ev.CallStarted: _on_call_started,
    ev.CallerPresent: _on_caller_present,
    ev.SpeechStarted: _on_speech_started,
    ev.SpeechStopped: _on_speech_stopped,
    ev.SpeechNotRecognized: _on_speech_not_recognized,
    ev.PartialTranscript: _on_partial,
    ev.FinalTranscript: _on_final_transcript,
    ev.RecordingDeclined: _on_recording_declined,
    ev.UserInterrupted: _on_user_interrupted,
    ev.LLMStarted: _on_llm_started,
    ev.LLMTextDelta: _on_llm_delta,
    ev.CallerMemoryLoaded: _on_caller_memory,
    ev.LLMToolUse: _on_tool_use,
    ev.LLMCompleted: _on_llm_completed,
    ev.LLMFailed: _on_llm_failed,
    ev.ToolCompleted: _on_tool_completed,
    ev.BotStartedSpeaking: _on_bot_started,
    ev.BotStoppedSpeaking: _on_bot_stopped,
    ev.IntentClassified: _on_intent_classified,
    ev.IntentClassificationFailed: _on_intent_failed,
    ev.ModelRouted: _on_model_routed,
    ev.ToolSlow: _on_tool_slow,
    ev.ProviderDegraded: _on_provider_degraded,
    ev.ProviderRecovered: _on_provider_recovered,
    ev.TransferFailed: _on_transfer_failed,
    ev.Hangup: _on_hangup,
}
