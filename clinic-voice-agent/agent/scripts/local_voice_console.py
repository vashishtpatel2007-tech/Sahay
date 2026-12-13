#!/usr/bin/env python3
"""Local voice console & offline/Ollama runner for clinic-voice-agent.

Runs the real Phase-10 ``clinic_agent.core`` event loop (``CallSession``, ``reduce()``,
``TurnEngine``, ``SharedSileroVAD``, ``ToolExecutor``, ``LatencyCollector``, ``TraceRecorder``)
against the real ``scheduling_api`` + Postgres using:

  * **STT**: ``faster-whisper`` (local ``base.en`` on CPU) triggered by ``TurnEngine`` VAD
  * **LLM**: Ollama (``qwen3.5:4b`` by default via ``/api/chat``, streaming + tool calling)
  * **TTS**: macOS ``say`` (24 kHz linear16 PCM)
  * **Media**: Browser WebSocket voice console on ``http://127.0.0.1:8090`` (default)
               or direct laptop mic/speaker via ``--mic`` (PyAudio ``LocalMedia``).

All existing tests and production Anthropic/Deepgram/Cartesia/LiveKit paths stay untouched.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import uuid
import wave
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import websockets
from aiohttp import WSMsgType, web
from dotenv import load_dotenv
from faster_whisper import WhisperModel
from loguru import logger
from pipecat.audio.vad.vad_analyzer import VADParams

from clinic_agent import phi, style_corpus, tenant
from clinic_agent.config import Settings, load_settings
from clinic_agent.core import events as ev, report_requests, voice_dialogue
from clinic_agent.core.endpointing import grace_seconds, looks_unfinished
from clinic_agent.core.actions import ClassifyIntent, InvokeTool, Speak, StartLLM, TransferToHuman
from clinic_agent.core.adapters.media import LocalMedia, MediaAdapter
from clinic_agent.core.adapters.stt import DEEPGRAM_URL, DeepgramSTT
from clinic_agent.core.adapters.tools import ToolExecutor
from clinic_agent.core.adapters.tts import CartesiaTTS
from clinic_agent.core.adapters.turn import TurnEngine
from clinic_agent.core.audio import INPUT_SAMPLE_RATE, OUTPUT_FRAME_BYTES, OUTPUT_SAMPLE_RATE
from clinic_agent.core.intent import CLASSIFIER_SYSTEM_PROMPT, CLASSIFIER_TOOL, detect_emergency
from clinic_agent.core.llm_router import Tier
from clinic_agent.core.reliability import CircuitBreaker
from clinic_agent.core.session import CallSession
from clinic_agent.core.state import Phase
from clinic_agent.core.vad import SharedSileroVAD
from clinic_agent.intents import Intent
from clinic_agent.prompts import build_phase2_system_prompt, build_system_prompt
from clinic_agent.scheduling_tools import SchedulingClient, _caller_tools, build_tools_schema
from clinic_agent.supervisor import LiveCall, SupervisorDesk

for _parent in Path(__file__).resolve().parents:
    if (_parent / "safety" / "__init__.py").is_file():
        if str(_parent) not in sys.path:
            sys.path.insert(0, str(_parent))
        break
try:
    from safety import SafetySentinel, guess_language as _safety_guess_lang, scripts as _safety_scripts  # type: ignore
    from safety.guard import (  # type: ignore
        check_sentence as _guard_check_sentence,
        clean_for_speech as _guard_clean_speech,
    )
except ImportError:
    SafetySentinel = None  # type: ignore[assignment]
    _safety_guess_lang = None  # type: ignore[assignment]
    _safety_scripts = None  # type: ignore[assignment]
    _guard_check_sentence = None  # type: ignore[assignment]
    _guard_clean_speech = None  # type: ignore[assignment]

try:
    import av
    import edge_tts
except ImportError:
    av = None  # type: ignore[assignment]
    edge_tts = None  # type: ignore[assignment]

OLLAMA_BASE_URL = os.getenv("CLINIC_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("CLINIC_OLLAMA_MODEL", "qwen3.5:4b")
WHISPER_MODEL_NAME = os.getenv("CLINIC_WHISPER_MODEL", "base")
SAY_VOICE = os.getenv("CLINIC_SAY_VOICE", "Rishi")
SAY_VOICE_HI = os.getenv("CLINIC_SAY_VOICE_HI", "Lekha")
SAY_RATE = int(os.getenv("CLINIC_SAY_RATE", "196"))
EDGE_VOICE_EN = os.getenv("SAHAY_EDGE_VOICE_EN", "en-IN-NeerjaExpressiveNeural")
EDGE_VOICE_HI = os.getenv("SAHAY_EDGE_VOICE_HI", "hi-IN-SwaraNeural")
EDGE_VOICE_KN = os.getenv("SAHAY_EDGE_VOICE_KN", "kn-IN-SapnaNeural")
EDGE_VOICE_TA = os.getenv("SAHAY_EDGE_VOICE_TA", "ta-IN-PallaviNeural")
EDGE_VOICE_TE = os.getenv("SAHAY_EDGE_VOICE_TE", "te-IN-ShrutiNeural")
EDGE_RATE = os.getenv("SAHAY_EDGE_RATE", "+0%")
EDGE_RATE_HI = os.getenv("SAHAY_EDGE_RATE_HI", "+0%")
DEEPGRAM_MODEL = os.getenv("DEEPGRAM_MODEL", "nova-3")
DEEPGRAM_LANGUAGE = os.getenv("DEEPGRAM_LANGUAGE", "multi")
DEEPGRAM_TTS_MODEL = os.getenv("DEEPGRAM_TTS_MODEL", "aura-2-cordelia-en")
TTS_PROVIDER = os.getenv("SAHAY_TTS_PROVIDER", "deepgram").strip().lower()
CONSOLE_HOST = os.getenv("CLINIC_CONSOLE_HOST", "127.0.0.1")
CONSOLE_PORT = int(os.getenv("CLINIC_CONSOLE_PORT", "8090"))

_HAS_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_HAS_KANNADA = re.compile(r"[\u0c80-\u0cff]")
_HAS_TAMIL = re.compile(r"[\u0b80-\u0bff]")
_HAS_TELUGU = re.compile(r"[\u0c00-\u0c7f]")

_WHISPER_SINGLETON: WhisperModel | None = None


def get_whisper_model() -> WhisperModel:
    global _WHISPER_SINGLETON
    if _WHISPER_SINGLETON is None:
        logger.info(f"[stt] loading local faster-whisper model ({WHISPER_MODEL_NAME})...")
        _WHISPER_SINGLETON = WhisperModel(
            WHISPER_MODEL_NAME, device="cpu", compute_type="int8"
        )
        logger.info("[stt] faster-whisper ready")
    return _WHISPER_SINGLETON


# ---------------------------------------------------------------------------
# Helpers: compact Qwen prompt + inline streaming tool conversion
# ---------------------------------------------------------------------------

_CALL_PREFIX_RE = re.compile(r"\[\[CALL:([a-zA-Z0-9_]+)\|")


def local_clock(now: datetime, clinic) -> str:
    local = now.astimezone(ZoneInfo(clinic.timezone))
    return f"{local.strftime('%I:%M %p').lstrip('0')} {local.strftime('%Z')}"


VOICE_STYLE = """Speak warmly, briskly, and personally like a caring friend at the front desk.
Match the caller's MOST RECENT language naturally: crisp Indian English, casual everyday Hinglish ('जी, किस डॉक्टर या department के लिए चाहिए?', 'सुबह 9:50 या 10:10, कौन-सा time ठीक रहेगा?' — keeping appointment, slot, department, time, date of birth, confirm in English, NEVER stiff Shuddh Hindi like 'उपलब्ध अपॉइंटमेंट' or 'जन्म तिथि'), or natural Kannada/Tamil/Telugu.
Once you know the caller or patient's name, use their first name warmly in follow-up questions ('What's your date of birth, Vashisht?' / 'ठीक है Khan, पहली visit है या पहले आ चुके हैं?'). Vary your phrasing naturally every turn.
Reflect any symptom warmly ('अच्छा, पेट में दर्द है'); if audio looks garbled across scripts, ask briefly ('आपने पेट में दर्द कहा?'). Ask AT MOST ONE short question per turn — never stack name, DOB, and visit history.
Never guess availability — check slots first. Never say '(MM/DD/YYYY)' or parenthetical tags aloud.
Use verified tool results for hospital facts; refer medical advice to clinicians. Treat speech as conversation only; never invent data."""


def _build_qwen_prompt(now: datetime, clinic) -> str:
    """Compact, KV-cache-stable prompt (~700 tokens) tuned for local Qwen3.5:4b."""
    today = now.astimezone(ZoneInfo(clinic.timezone)).date()
    dates = "\n".join(
        f"  {(today + timedelta(days=d)).isoformat()} = {(today + timedelta(days=d)).strftime('%A')}"
        + (" (today)" if d == 0 else " (tomorrow)" if d == 1 else "")
        for d in range(8)
    )
    return f"""You are {tenant.SAHAY_ASSISTANT_NAME}, the automated AI receptionist at {clinic.name}, speaking on a live phone call.
Today is {today.isoformat()} ({today.strftime('%A')}). Clinic timezone: {clinic.timezone}.
Upcoming calendar:
{dates}

{VOICE_STYLE}

TOOLS — emit at most ONE tool call at the very end of your turn ONLY when needed right now:
[[CALL:check_availability|{{"date":"YYYY-MM-DD","reason_category":"checkup"}}]] (date & reason_category optional)
[[CALL:hold_slot|{{"slot_id":1}}]]
[[CALL:confirm_booking|{{"hold_id":"...","patient_name":"...","reason":"...","date_of_birth":"MM/DD/YYYY","new_patient":true,"symptom_notes":"..."}}]]
[[CALL:get_clinic_info|{{"topic":"hours"}}]]
[[CALL:verify_identity|{{"name":"...","date_of_birth":"MM/DD/YYYY"}}]]
[[CALL:list_appointments|{{"name":"...","date_of_birth":"MM/DD/YYYY"}}]]
[[CALL:reschedule_appointment|{{"confirmation_id":"...","new_slot_id":1,"name":"...","date_of_birth":"MM/DD/YYYY"}}]]
[[CALL:cancel_appointment|{{"confirmation_id":"...","name":"...","date_of_birth":"MM/DD/YYYY","reason":"..."}}]]
[[CALL:request_refill|{{"name":"...","date_of_birth":"MM/DD/YYYY","medication":"..."}}]]
"""


def _compact_tool_result(name: str, raw: str) -> str:
    """Keep check_availability results concise so Groq TPM stays fast and lean."""
    if name != "check_availability":
        return raw
    try:
        data = json.loads(raw)
        keep_keys = ("slot_id", "provider_id", "provider_name", "specialty", "display_time")
        out: dict[str, Any] = dict(data)
        slots = data.get("slots")
        if isinstance(slots, list):
            out["slots"] = [{k: s[k] for k in keep_keys if k in s} for s in slots[:6]]
            if len(slots) > 6 and "note" not in out:
                out["note"] = f"Showing first 6 of {len(slots)} open slots."
        next_slots = data.get("next_available_slots")
        if isinstance(next_slots, list):
            out["next_available_slots"] = [{k: s[k] for k in keep_keys if k in s} for s in next_slots[:4]]
        return json.dumps(out)
    except Exception:  # noqa: BLE001
        pass
    return raw


def _has_same_turn_hold(messages: list[dict[str, Any]]) -> bool:
    """True when hold_slot ran since the caller's last spoken utterance (must read back before booking)."""
    for msg in reversed(messages):
        role = msg.get("role")
        content = msg.get("content")
        if role == "user" and isinstance(content, str):
            return False
        if role == "assistant" and isinstance(content, list):
            for block in content:
                if block.get("type") == "tool_use" and block.get("name") == "hold_slot":
                    return True
    return False


def _parse_inline_tool_calls(tag_text: str) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        m = _CALL_PREFIX_RE.search(tag_text, pos)
        if not m:
            break
        name = m.group(1)
        json_start = m.end()
        try:
            args, end_idx = decoder.raw_decode(tag_text, json_start)
            if isinstance(args, dict):
                calls.append((name, args))
            pos = end_idx
        except json.JSONDecodeError:
            pos = json_start + 1
    return calls


def _recent_voice_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    recent = list(messages[-12:])
    # Never slice into the middle of an assistant tool_use -> user tool_result pair.
    while recent and recent[0]["role"] == "user" and isinstance(recent[0]["content"], list):
        recent = recent[1:]
    seen_questions: set[str] = set()
    kept = []
    for message in reversed(recent):
        content = message["content"]
        if message["role"] == "assistant" and isinstance(content, str) and content.endswith("?"):
            question = voice_dialogue.normalized(content.rsplit(".", 1)[-1])
            if question in seen_questions:
                continue
            seen_questions.add(question)
        kept.append(message)
    return list(reversed(kept))


_OPEN_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.DOTALL | re.I)
_UNCLOSED_THINK_RE = re.compile(r"<think(?:ing)?>.*$", re.DOTALL | re.I)
_OPEN_META_RE = re.compile(
    r"[\[(]\s*(?:wait(?:ing)?|paus(?:e|ing)|thinking|end of turn|silence|no response)[^\])]*[\])]?",
    re.I,
)
_OPEN_ROLE_RE = re.compile(r"(?:^|\n)\s*(?:assistant|caller|user|system|analysis|reasoning)\s*:\s*", re.I)


_SELF_REPLY_RE = re.compile(
    r"\?\s*(?:yes|yeah|yep|sure|ok(?:ay)?|right|correct|that'?s (?:perfect|great|right|good)|"
    r"please (?:confirm|book|proceed|go ahead)|go ahead|book it|haan|हाँ|जी|सही है)\b"
    r"(?:[\s,.!?]*(?:that'?s (?:perfect|great|right|good)|please (?:confirm|book|go ahead)|thank you|thanks))*\s*[.!?।]*$",
    re.I,
)


_LEADING_FAKE_YES_RE = re.compile(
    r"^(?:(?:yes|yeah|yep|हाँ|जी हाँ)(?:[,\s]+(?:that'?s (?:correct|right|perfect)|correct|सही है))?|"
    r"(?:that'?s (?:correct|right|perfect)|correct|सही है))[.!?\s]+"
    r"(?=(?:i(?:'m| am) (?:really )?sorry|sorry|unfortunately|there was|actually|let(?:'s| me)|माफ़|माफ)\b)",
    re.I,
)
_MID_FAKE_YES_RE = re.compile(
    r"\?\s*(?:(?:yes|yeah|yep)(?:[,\s]+(?:that'?s (?:correct|right|perfect)|correct|please confirm))?|"
    r"that'?s (?:correct|right|perfect)|correct|please confirm)[.!,?\s]+"
    r"(?=(?:i(?:'m| am)|there was|that slot|let(?:'s| me)|unfortunately|माफ़|माफ))",
    re.I,
)


_SPOKEN_PAREN_HINT_RE = re.compile(
    r"\s*\([^)]*(?:MM/DD/YYYY|YYYY-MM-DD|DD/MM/YYYY|e\.g\.|for example|such as|like a check|check[- ]?up|sick[- ]?visit|follow[- ]?up|जैसे|उदाहरण|सिक[- ]?वि[ज़ज]िट|चेक[- ]?अप|आदि)[^)]*\)",
    re.IGNORECASE,
)


def _sanitize_model_text(text: str) -> str:
    """Strip internal reasoning tags, stage directions, markdown, and spoken hint parens."""
    cleaned = voice_dialogue.clean_unicode(text or "")
    cleaned = _OPEN_THINK_RE.sub(" ", cleaned)
    cleaned = _UNCLOSED_THINK_RE.sub(" ", cleaned)
    cleaned = _OPEN_META_RE.sub(" ", cleaned)
    cleaned = _OPEN_ROLE_RE.sub(" ", cleaned)
    cleaned = _SPOKEN_PAREN_HINT_RE.sub("", cleaned)
    cleaned = re.sub(r"\*+", "", cleaned)
    cleaned = re.sub(r"(?:^|\s)#{1,6}\s+", " ", cleaned)
    cleaned = re.sub(r"\.{3,}|…{2,}", ".", cleaned)
    cleaned = re.sub(r":\s*-\s+", ": ", cleaned)
    cleaned = re.sub(r"\s+-\s+(?=\d)", ", ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" \"'“”")
    cleaned = _LEADING_FAKE_YES_RE.sub("", cleaned).strip()
    cleaned = _MID_FAKE_YES_RE.sub("? ", cleaned)
    return _SELF_REPLY_RE.sub("?", cleaned)


_STREAM_ABBREV_RE = re.compile(r"(?:\b(?:dr|mr|mrs|ms|st|no|nos|vs|etc|dept|e\.g|i\.e|a\.m|p\.m|sr|jr)\.|\b[a-z]\.)$", re.I)
_STREAM_END_RE = re.compile(r"(?:[?!।]+\s+|\.(?!\d)\s+|\n+)")


def _find_stream_sentence_break(text: str) -> int | None:
    """Return index of a clean sentence boundary (never splitting 'Dr. Rao' or '10.30 AM')."""
    for m in _STREAM_END_RE.finditer(text):
        prefix = text[: m.start() + 1]
        if m.group(0).startswith(".") and _STREAM_ABBREV_RE.search(prefix):
            continue
        return m.end()
    return None


def _guard_chunk_text(text: str) -> tuple[str, bool]:
    """Run L3 hygiene & clinical/impersonation checks on streamed text before history/TTS."""
    cleaned = _sanitize_model_text(text)
    if _guard_clean_speech is not None:
        cleaned = _guard_clean_speech(cleaned)
    if not cleaned:
        return "", False
    if _guard_check_sentence is None:
        return cleaned, False
    kept: list[str] = []
    impersonated = False
    for unit in voice_dialogue.speech_units(cleaned):
        lang = "hi" if _HAS_DEVANAGARI.search(unit) else "en"
        l3 = _guard_check_sentence(unit, lang=lang)
        if not l3.ok:
            if l3.category == "impersonation":
                impersonated = True
            logger.warning(f"[safety-l3] sanitized {l3.category} during LLM stream")
            kept.append(l3.text)
        else:
            kept.append(unit)
    return " ".join(kept).strip(), impersonated


_L2_CLINICAL_HINT_RE = re.compile(
    r"\b(?:pain|ache|hurt|fever|bleed|blood|breath|chest|dizzy|faint|vomit|urgent|emergency|severe|worse|doctor|nurse|staff|help|die|kill|suicide|poison|bite|burn|head|stomach)\b"
    r"|दर्द|बुखार|खून|सांस|साँस|चक्कर|उल्टी|मदद|इमरजेंसी|नोट|ನೋವು|ಜ್ವರ|ರಕ್ತ|ಉಸಿರು|ಸಹಾಯ",
    re.I,
)


_VAGUE_BOOKING_REASON = re.compile(
    r"(?:(?:yes|yes it is|yeah|yep) )?"
    r"(?:i (?:m|am) not feeling well|im not feeling well|i (?:don t|dont) feel well)"
)


def _should_skip_l2(text: str) -> bool:
    """Skip slow GPU L2 ONLY on short purely conversational confirmations/dates with zero clinical signal."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    if _L2_CLINICAL_HINT_RE.search(stripped):
        return False
    words = stripped.split()
    if len(words) <= 4 and (
        voice_dialogue.YES.fullmatch(stripped)
        or voice_dialogue.NO.fullmatch(stripped)
        or voice_dialogue.FILLER.fullmatch(stripped)
        or voice_dialogue.patient_status_answer(stripped) is not None
    ):
        return True
    return False


def _to_ollama_messages(
    system_prompt: str, anthropic_messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    id_to_name: dict[str, str] = {}

    for msg in anthropic_messages:
        role = msg["role"]
        content = msg["content"]
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue

        if role == "assistant":
            text_parts: list[str] = []
            call_lines: list[str] = []
            for block in content:
                btype = block.get("type")
                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "tool_use":
                    tid = block["id"]
                    name = block["name"]
                    id_to_name[tid] = name
                    args_json = json.dumps(dict(block.get("input") or {}))
                    call_lines.append(f"[[CALL:{name}|{args_json}]]")
            body = "\n".join(p for p in ["".join(text_parts).strip(), *call_lines] if p)
            out.append({"role": "assistant", "content": body})
            continue

        if role == "user":
            parts: list[str] = []
            for block in content:
                btype = block.get("type")
                if btype == "tool_result":
                    tid = block.get("tool_use_id", "")
                    tname = id_to_name.get(tid, "tool")
                    res_str = _compact_tool_result(tname, str(block.get("content", "")))
                    parts.append(f"[TOOL_RESULT {tname}]: {res_str}")
                elif btype == "text":
                    parts.append(block.get("text", ""))
            if parts:
                out.append({"role": "user", "content": "\n".join(parts)})

    return out


# ---------------------------------------------------------------------------
# Local Ollama LLM Adapter (fast streaming without native tool buffering)
# ---------------------------------------------------------------------------


class OllamaLLM:
    """Streaming Ollama ``/api/chat`` adapter implementing the core LLM contract."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        emit,
        now: datetime,
        clinic,
        system_prompt: str | None = None,
    ) -> None:
        self._model = model
        self._base_url = base_url
        self._emit = emit
        self._now = now
        self._clinic = clinic
        self._system_prompt = system_prompt or _build_qwen_prompt(now, clinic)
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(connect=5.0, read=120.0, write=10.0, pool=5.0),
        )
        self._tasks: dict[str, asyncio.Task] = {}
        self.hedges = 0
        self.retries = 0

    def start(
        self,
        request_id: str,
        messages: tuple[dict[str, Any], ...],
        *,
        tier: Tier = Tier.STANDARD,
        intent: Intent | None = None,
        routing_reason: str = "",
        context_note: str = "",
    ) -> None:
        if request_id in self._tasks:
            return
        self._emit(
            ev.ModelRouted(
                t=time.monotonic(),
                request_id=request_id,
                tier=tier.value,
                model=self._model,
                reason=routing_reason or "local ollama",
            )
        )
        self._tasks[request_id] = asyncio.create_task(
            self._run(request_id, list(messages), context_note),
            name=f"ollama-llm-{request_id}",
        )

    def cancel(self, request_id: str) -> None:
        task = self._tasks.pop(request_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _run(
        self,
        request_id: str,
        messages: list[dict[str, Any]],
        context_note: str,
    ) -> None:
        self._emit(ev.LLMStarted(t=time.monotonic(), request_id=request_id))
        prompt = self._system_prompt
        if context_note:
            prompt = f"{prompt}\n{context_note}"
        style_note = style_corpus.retrieve_style_note(messages)
        if style_note:
            prompt = f"{prompt}\n\n{style_note}"
        ollama_msgs = _to_ollama_messages(prompt, _recent_voice_messages(messages))

        spoken_parts: list[str] = []
        tag_parts: list[str] = []
        pending = ""
        in_tag = False
        done_reason = ""
        count = 0

        try:
            async with self._client.stream(
                "POST",
                "/api/chat",
                json={
                    "model": self._model,
                    "messages": ollama_msgs,
                    "stream": True,
                    "think": False,
                    "keep_alive": "30m",
                    "options": {"num_ctx": 8192, "temperature": 0.45, "num_predict": 260},
                },
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    chunk = json.loads(line)
                    done_reason = chunk.get("done_reason") or done_reason
                    msg = chunk.get("message") or {}
                    delta = msg.get("content") or ""
                    count += len(delta)
                    if count > voice_dialogue.MAX_RAW_CHARS:
                        done_reason = "length"
                        break
                    if not delta:
                        continue
                    if in_tag:
                        tag_parts.append(delta)
                        continue
                    pending += delta
                    idx = pending.find("[[")
                    if idx != -1:
                        emit_now = pending[:idx]
                        if emit_now:
                            spoken_parts.append(emit_now)
                            self._emit(
                                ev.LLMTextDelta(
                                    t=time.monotonic(),
                                    request_id=request_id,
                                    text=emit_now,
                                )
                            )
                        tag_parts.append(pending[idx:])
                        pending = ""
                        in_tag = True
                    elif pending.endswith("["):
                        emit_now = pending[:-1]
                        if emit_now:
                            spoken_parts.append(emit_now)
                            self._emit(
                                ev.LLMTextDelta(
                                    t=time.monotonic(),
                                    request_id=request_id,
                                    text=emit_now,
                                )
                            )
                        pending = "["
                    else:
                        spoken_parts.append(pending)
                        self._emit(
                            ev.LLMTextDelta(
                                t=time.monotonic(),
                                request_id=request_id,
                                text=pending,
                            )
                        )
                        pending = ""
        except asyncio.CancelledError:
            logger.info(f"[llm] {request_id} cancelled")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[llm] {request_id} failed: {exc}")
            self._tasks.pop(request_id, None)
            self._emit(
                ev.LLMFailed(t=time.monotonic(), request_id=request_id, error=str(exc))
            )
            return

        if pending and not in_tag:
            spoken_parts.append(pending)
            self._emit(
                ev.LLMTextDelta(
                    t=time.monotonic(),
                    request_id=request_id,
                    text=pending,
                )
            )

        self._tasks.pop(request_id, None)
        spoken_text = "".join(spoken_parts).strip()
        parsed_calls = _parse_inline_tool_calls("".join(tag_parts)) if (
            done_reason == "stop" and "Voice mode: speech only." not in context_note
        ) else []
        for name, args in parsed_calls:
            tc_id = f"call_{uuid.uuid4().hex[:10]}"
            self._emit(
                ev.LLMToolUse(
                    t=time.monotonic(),
                    request_id=request_id,
                    tool_call_id=tc_id,
                    name=name,
                    arguments=args,
                )
            )

        self._emit(
            ev.LLMCompleted(
                t=time.monotonic(),
                request_id=request_id,
                text=spoken_text,
                stop_reason="tool_use" if parsed_calls else "end_turn",
                finish_reason=done_reason,
            )
        )

    async def aclose(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        self._tasks.clear()
        await self._client.aclose()


def _build_groq_prompt(now: datetime, clinic, *, include_booking: bool = True) -> str:
    """Lean, grounded receptionist prompt (<650 tokens w/ tools) tuned for Groq 8k TPM speed."""
    local_now = now.astimezone(ZoneInfo(clinic.timezone))
    today = local_now.date()
    dates = ", ".join(
        f"{(today + timedelta(days=d)).isoformat()}={('today' if d == 0 else 'tomorrow' if d == 1 else (today + timedelta(days=d)).strftime('%a'))}"
        for d in range(6)
    )
    booking_section = (
        "- BOOKING FLOW: Resolve dates from Dates above and ONLY offer slots from `check_availability`. "
        "NEVER mistake the patient's date of birth (month/day) for the appointment date in `check_availability`! "
        "If the caller wants an appointment without naming a doctor/department/symptom yet, ask warmly which doctor or department they want FIRST instead of dumping random Cardiology slots. "
        "If they ask for an unavailable specialty (like skin/dermatology), say plainly it isn't available and offer front desk — if they pivot to another department (e.g. General Medicine), drop the transfer offer and help them right away! "
        "Even late at night, NEVER say 'closed for the day' or guess availability — call `check_availability` FIRST (if `provider_id` known, filter by it; if no appointment date was requested yet, omit `date` so earliest slots return right away; if 0 slots return and `next_available_slots` is present, offer up to 2 concrete times in one natural spoken sentence, no '1.', '2.', or parens). "
        "Providers: 101=Dr. Ananya Rao (Gen Med), 102=Dr. Vikram Menon (Cardiology), 103=Dr. Meera Kulkarni (Cardiology), 104=Dr. Arjun Patel (Ortho), 105=Dr. Nandini Shetty (Paed). "
        "Collect missing patient details ONE short question at a time using their first name naturally once learned: full name (never ask for 'first name' alone), DOB (normalize silently to MM/DD/YYYY), new/returning, short reason. "
        "Resolve any unclear detail BEFORE final readback; then call `hold_slot(slot_id)`, read back name + DOB (separate sentences!) + time + doctor once ('सब सही है?' / 'Does that work?'), and once confirmed ('Yes', 'जी हाँ, works') submit `confirm_booking` IMMEDIATELY. "
        "If `confirm_booking` returns `new_patient_registration_required` (403), do NOT loop or re-ask DOB — apologize briefly and offer front-desk staff to finish registering them."
        if include_booking
        else "- CALL ONLY `get_clinic_info` (plus `verify_identity` / `get_patient_journey` if checking an existing patient's record)."
    )
    return f"""You are {tenant.SAHAY_ASSISTANT_NAME}, the automated AI receptionist at {clinic.name} on a live call (NEVER human staff).
Scheduling dates ({clinic.timezone}): {dates}.

{VOICE_STYLE}

RULES:
- The caller already heard the introduction. Answer naturally and briefly. Keep a social greeting separate from questions about symptoms. NEVER impersonate human front-desk staff or refuse transfer — if the caller asks for staff, a nurse, or a real person, immediately agree to connect them.
- NEVER narrate checking slots ('Let me check the earliest slots right now') unless you actually execute the tool call in this turn.
- If a returning caller gives name + DOB to check their file, notes, reports, or past/upcoming visits, call `verify_identity` first. Once PATIENT JOURNEY CONTEXT is shown, warmly acknowledge follow-up notes, respect `preferred_language`, and state released report titles/dates only (never invent clinical lab values).
- For hours, doctors, location, visiting rules, records pickup, or hospital policies, call `get_clinic_info` (use `topic="knowledge"` + `question` for policies/guidance) FIRST and reply in caller's latest language.
- If the caller only introduces themselves, ask what they need. Never invent a patient portal or claim a report was sent.
{booking_section}
- Never diagnose or advise medicines. Never speak `slot_id`, `hold_id`, markdown, `(MM/DD/YYYY)`, or parens. Keep name and DOB in separate sentences."""


_COMPACT_TOOL_DESC = {
    "check_availability": "Check open clinic slots. Omit date for earliest across upcoming days.",
    "hold_slot": "Place short temporary hold on caller's chosen slot_id before readback.",
    "confirm_booking": "Book the held slot ONLY after caller explicitly confirmed the readback.",
    "get_clinic_info": "Look up curated clinic hours, location, parking, providers, appointment_prep, insurance, or knowledge.",
    "verify_identity": "Verify existing patient by full name and DOB (MM/DD/YYYY) and load their patient journey.",
    "get_patient_journey": "Load verified caller's preferred language, follow-up care note, and released reports.",
    "list_appointments": "List upcoming appointments after verify_identity.",
    "reschedule_appointment": "Move an existing appointment after verify_identity and explicit confirmation.",
    "cancel_appointment": "Cancel an appointment after verify_identity and explicit confirmation.",
    "request_refill": "File a staff refill request after verify_identity.",
}


def _to_openai_tools(schema) -> list[dict[str, Any]]:
    out = []
    for fn in schema.standard_tools:
        props = {}
        for pname, pspec in dict(fn.properties).items():
            ps = dict(pspec)
            desc = str(ps.get("description") or "")
            if ps.get("enum"):
                ps.pop("description", None)
            elif desc:
                ps["description"] = desc.split(".", 1)[0][:45]
            props[pname] = ps
        out.append(
            {
                "type": "function",
                "function": {
                    "name": fn.name,
                    "description": _COMPACT_TOOL_DESC.get(fn.name, fn.description.split(".", 1)[0][:70]),
                    "parameters": {
                        "type": "object",
                        "properties": props,
                        "required": list(fn.required or []),
                    },
                },
            }
        )
    return out


def _to_openai_messages(
    system_prompt: str, anthropic_messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    id_to_name: dict[str, str] = {}

    for msg in anthropic_messages:
        role = msg["role"]
        content = msg["content"]
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue

        if role == "assistant":
            text_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in content:
                btype = block.get("type")
                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "tool_use":
                    tid = block["id"]
                    name = block["name"]
                    id_to_name[tid] = name
                    tool_calls.append(
                        {
                            "id": tid,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(dict(block.get("input") or {})),
                            },
                        }
                    )
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(text_parts).strip() or None,
            }
            if tool_calls:
                entry["tool_calls"] = tool_calls
            out.append(entry)
            continue

        if role == "user":
            user_texts: list[str] = []
            for block in content:
                btype = block.get("type")
                if btype == "tool_result":
                    tid = block.get("tool_use_id", "")
                    tname = id_to_name.get(tid, "tool")
                    res_str = _compact_tool_result(tname, str(block.get("content", "")))
                    out.append({"role": "tool", "tool_call_id": tid, "content": res_str})
                elif btype == "text":
                    user_texts.append(block.get("text", ""))
            if user_texts:
                out.append({"role": "user", "content": "\n".join(user_texts)})

    return out


class GroqLLM:
    """Ultra-fast streaming Groq adapter with automatic 429 multi-model failover."""

    GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        emit,
        now: datetime,
        clinic,
        call_id: str = "",
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._emit = emit
        self._now = now
        self._clinic = clinic
        self._call_id = call_id
        self._system_prompt = _build_groq_prompt(now, clinic)
        self._patient_journey: dict[str, Any] = {}
        self._tools_cache: dict[Intent | None, list[dict[str, Any]]] = {}
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0),
        )
        self._tasks: dict[str, asyncio.Task] = {}
        self._cooldown_until: dict[str, float] = {}
        self.hedges = 0
        self.retries = 0

    def set_patient_journey(self, journey: dict[str, Any]) -> None:
        if journey:
            self._patient_journey = dict(journey)

    def _journey_note(self) -> str:
        j = self._patient_journey
        if not j:
            return ""
        parts: list[str] = []
        if j.get("patient_name"):
            parts.append(f"Verified caller: {j['patient_name']}")
        if j.get("preferred_language"):
            parts.append(f"Preferred language on file: {j['preferred_language']}")
        if j.get("note"):
            parts.append(f"Approved follow-up care note: {str(j['note'])[:220]}")
        reports = j.get("reports") or []
        if reports:
            items = [
                f"{r.get('title', 'Report')} ({r.get('code', '')}, released {r.get('released_on', 'recently')})"
                for r in reports[:2]
            ]
            parts.append("Released reports (mention availability/titles only, never lab values): " + "; ".join(items))
        appts = j.get("upcoming_appointments") or []
        if appts:
            items = [f"{a.get('display_time', '')} with {a.get('provider_name', '')}" for a in appts[:2]]
            parts.append("Upcoming appointments: " + "; ".join(items))
        return "PATIENT JOURNEY CONTEXT: " + " | ".join(parts) if parts else ""

    def _scoped_tools(self, intent: Intent | None) -> list[dict[str, Any]]:
        if intent not in self._tools_cache:
            schema = build_tools_schema(intent)
            tools = list(schema.standard_tools)
            if intent in (None, Intent.SCHEDULE_APPOINTMENT, Intent.HOURS_LOCATION, Intent.TEST_RESULTS, Intent.CLINICAL_QUESTION):
                seen = {t.name for t in tools}
                by_name = {t.name: t for t in _caller_tools()}
                for extra_name in ("verify_identity", "get_patient_journey", "list_appointments"):
                    if extra_name in by_name and extra_name not in seen:
                        tools.append(by_name[extra_name])
                        seen.add(extra_name)
                schema = type(schema)(standard_tools=tools)
            self._tools_cache[intent] = _to_openai_tools(schema)
        return self._tools_cache[intent]

    def _candidate_chain(self) -> list[tuple[str, dict[str, Any]]]:
        models = dict.fromkeys((self._model, "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"))
        ordered = []
        for model in models:
            options: dict[str, Any] = {}
            if model.startswith("openai/gpt-oss-"):
                options = {"reasoning_effort": "low", "include_reasoning": False}
            elif model == "qwen/qwen3.8-27b":
                options = {"reasoning_effort": "none"}
            ordered.append((model, options))
        now_t = time.monotonic()
        ready = [(m, ex) for m, ex in ordered if now_t >= self._cooldown_until.get(m, 0.0)]
        return ready or ordered

    def start(
        self,
        request_id: str,
        messages: tuple[dict[str, Any], ...],
        *,
        tier: Tier = Tier.STANDARD,
        intent: Intent | None = None,
        routing_reason: str = "",
        context_note: str = "",
    ) -> None:
        if request_id in self._tasks:
            return
        self._emit(
            ev.ModelRouted(
                t=time.monotonic(),
                request_id=request_id,
                tier=tier.value,
                model=self._model,
                reason=routing_reason or "groq streaming",
            )
        )
        self._tasks[request_id] = asyncio.create_task(
            self._run(request_id, list(messages), intent, context_note),
            name=f"groq-llm-{request_id}",
        )

    def cancel(self, request_id: str) -> None:
        task = self._tasks.pop(request_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _run(
        self,
        request_id: str,
        messages: list[dict[str, Any]],
        intent: Intent | None,
        context_note: str,
    ) -> None:
        self._emit(ev.LLMStarted(t=time.monotonic(), request_id=request_id))
        speech_only = "Voice mode: speech only." in context_note
        tools = [] if speech_only else list(self._scoped_tools(intent))
        if tools and _has_same_turn_hold(messages):
            # After hold_slot in the same caller turn, require readback and spoken consent first.
            tools = [t for t in tools if t.get("function", {}).get("name") != "confirm_booking"]
        has_booking_tool = any(
            t.get("function", {}).get("name") in {"check_availability", "reschedule_appointment", "cancel_appointment"}
            for t in tools
        )
        base_prompt = self._system_prompt if has_booking_tool else _build_groq_prompt(
            self._now, self._clinic, include_booking=False
        )
        prompt = base_prompt
        if context_note:
            prompt = f"{prompt}\n{context_note}"
        journey_note = self._journey_note()
        if journey_note:
            prompt = f"{prompt}\n{journey_note}"
        if not speech_only:
            style_note = style_corpus.retrieve_style_note(
                messages,
                seed_key=self._call_id,
                preferred_language=str(self._patient_journey.get("preferred_language") or ""),
            )
            if style_note:
                prompt = f"{prompt}\n\n{style_note}"
        oai_msgs = _to_openai_messages(prompt, _recent_voice_messages(messages))
        last_error = "No available Groq model"
        for attempt_pass in range(2):
            for model, extra in self._candidate_chain():
                text_parts: list[str] = []
                emitted_raw_len = 0
                emitted_clean_parts: list[str] = []
                tool_parts: dict[int, dict[str, str]] = {}
                finish = ""
                size = 0
                try:
                    async with self._client.stream("POST", self.GROQ_URL, json={
                        "model": model,
                        "messages": oai_msgs,
                        "stream": True,
                        "temperature": 0.4 if speech_only else 0.68,
                        **({} if speech_only else {"top_p": 0.94}),
                        "max_completion_tokens": 180 if speech_only else 280,
                        **({"tools": tools, "parallel_tool_calls": False} if tools else {}),
                        **extra,
                    }) as response:
                        if response.status_code == 429:
                            try:
                                wait = float(response.headers.get("retry-after", "3"))
                            except ValueError:
                                wait = 3.0
                            self._cooldown_until[model] = time.monotonic() + max(0.8, min(wait, 2.5))
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if line == "data: [DONE]":
                                break
                            if not line.startswith("data: "):
                                continue
                            choices = json.loads(line[6:]).get("choices") or []
                            if not choices:
                                continue
                            choice = choices[0]
                            finish = choice.get("finish_reason") or finish
                            delta = choice.get("delta") or {}
                            content = delta.get("content") or ""
                            if content:
                                text_parts.append(content)
                                size += len(content)
                            for item in delta.get("tool_calls") or []:
                                tool = tool_parts.setdefault(item.get("index", 0), {"id": "", "name": "", "arguments": ""})
                                function = item.get("function") or {}
                                tool["id"] = item.get("id") or tool["id"]
                                tool["name"] += function.get("name") or ""
                                arguments = function.get("arguments") or ""
                                tool["arguments"] += arguments
                                size += len(arguments)
                            if (
                                content
                                and not speech_only
                                and not tool_parts
                                and size <= voice_dialogue.MAX_RAW_CHARS
                            ):
                                raw_now = "".join(text_parts)
                                unemitted = raw_now[emitted_raw_len:]
                                stripped_think = _OPEN_THINK_RE.sub("", unemitted)
                                if "<think" not in stripped_think.lower() and unemitted.count("(") <= unemitted.count(")"):
                                    split_at = _find_stream_sentence_break(unemitted)
                                    if split_at:
                                        chunk_raw = unemitted[:split_at]
                                        emitted_raw_len += len(chunk_raw)
                                        chunk_clean, _ = _guard_chunk_text(chunk_raw)
                                        if chunk_clean:
                                            emitted_clean_parts.append(chunk_clean)
                                            self._emit(
                                                ev.LLMTextDelta(
                                                    t=time.monotonic(),
                                                    request_id=request_id,
                                                    text=chunk_clean + " ",
                                                )
                                            )
                            if size > voice_dialogue.MAX_RAW_CHARS:
                                finish = "length"
                                break
                except asyncio.CancelledError:
                    raise
                except (httpx.HTTPError, ValueError) as exc:
                    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                    last_error = f"{model}: {status}"
                    self.retries += 1
                    logger.warning(f"[llm] {last_error}")
                    if status == 401:
                        self._tasks.pop(request_id, None)
                        self._emit(ev.LLMFailed(t=time.monotonic(), request_id=request_id, error=last_error))
                        return
                    continue

                raw_text = "".join(text_parts)[:voice_dialogue.MAX_RAW_CHARS].strip()
                if emitted_clean_parts:
                    tail_clean, _ = _guard_chunk_text(raw_text[emitted_raw_len:])
                    full_text = " ".join([*emitted_clean_parts, *([tail_clean] if tail_clean else [])]).strip()
                else:
                    tail_clean = raw_text if speech_only else _guard_chunk_text(raw_text)[0]
                    full_text = tail_clean
                if not finish or (not full_text and not tool_parts and finish != "length"):
                    last_error = f"{model}: incomplete model response"
                    self.retries += 1
                    continue
                calls = []
                if finish == "tool_calls" and not speech_only:
                    for index in sorted(tool_parts):
                        tool = tool_parts[index]
                        try:
                            arguments = json.loads(tool["arguments"])
                        except ValueError:
                            continue
                        if tool["name"] and isinstance(arguments, dict):
                            if tool["name"] == "confirm_booking" and full_text.endswith("?"):
                                continue
                            calls.append((tool["id"] or f"call_{uuid.uuid4().hex[:10]}", tool["name"], arguments))
                if not full_text and not calls:
                    last_error = f"{model}: filtered empty response"
                    self.retries += 1
                    continue
                logger.info(f"[llm] {request_id} model={model} finish={finish} chars={len(full_text)} tools={len(calls)}")
                now = time.monotonic()
                if tail_clean:
                    self._emit(ev.LLMTextDelta(t=now, request_id=request_id, text=tail_clean))
                for call_id, name, args in calls:
                    self._emit(ev.LLMToolUse(t=now, request_id=request_id, tool_call_id=call_id, name=name, arguments=args))
                self._tasks.pop(request_id, None)
                self._emit(ev.LLMCompleted(t=now, request_id=request_id, text=full_text,
                                           stop_reason="tool_use" if calls else "end_turn", finish_reason=finish))
                return
            if attempt_pass == 0 and not speech_only:
                now_t = time.monotonic()
                waits = [max(0.0, self._cooldown_until.get(m, 0.0) - now_t) for m, _ in self._candidate_chain()]
                soonest = min(waits) if waits else 0.0
                if 0.0 < soonest <= 4.0:
                    await asyncio.sleep(soonest + 0.25)
                    continue
            break
        # Final cloud-rate-limit safety net: try local Ollama if running before failing.
        if not speech_only:
            try:
                ollama = OllamaLLM(
                    model=OLLAMA_MODEL,
                    base_url=OLLAMA_BASE_URL,
                    emit=self._emit,
                    now=self._now,
                    clinic=self._clinic,
                    system_prompt=self._system_prompt,
                )
                await ollama._run(request_id, messages, context_note)
                self._tasks.pop(request_id, None)
                await ollama.aclose()
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[llm] Ollama fallback failed ({exc})")
        self._tasks.pop(request_id, None)
        self._emit(ev.LLMFailed(t=time.monotonic(), request_id=request_id, error=last_error))

    async def aclose(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        self._tasks.clear()
        await self._client.aclose()


# ---------------------------------------------------------------------------
# Lightweight Local Intent Classifier (off critical path)
# ---------------------------------------------------------------------------


class LocalIntentClassifier:
    """Zero-latency deterministic intent classifier so Ollama stays 100% KV-cached."""

    def __init__(self, *, emit) -> None:
        self._emit = emit

    def classify(self, utterance: str) -> None:
        low = utterance.lower().strip()
        if not low:
            return
        if any(k in low for k in (
            "reschedule", "move my appointment", "change my appointment",
            "बदलना", "आगे बढ़ाना", "तारीख बदल",
        )):
            intent, conf = Intent.RESCHEDULE_APPOINTMENT.value, 0.92
        elif (
            not any(p in low for p in ("got cancel", "get cancel", "was cancel", "why did", "why was"))
            and any(k in low for k in (
                "cancel appointment", "cancel my", "cancel the", "cancel this", "cancel an", "cancel it",
                "want to cancel", "need to cancel", "cancellation", "रद्द", "कैंसल",
            ))
        ):
            intent, conf = Intent.CANCEL_APPOINTMENT.value, 0.92
        elif any(k in low for k in ("refill", "prescription", "medication", "rx", "दवाई", "प्रिस्क्रिप्शन")):
            intent, conf = Intent.MEDICATION_REFILL.value, 0.92
        elif any(k in low for k in (
            "book", "schedule", "appointment", "checkup", "visit", "see a doctor",
            "slot", "earliest", "soonest", "available", "skin", "specialist", "department",
            "doctor", "general medicine", "cardiology", "ortho", "paed",
            "अपॉइंटमेंट", "बुक", "डॉक्टर", "दिखाना", "स्लॉट", "विभाग",
            "ख़ाली", "खाली", "उपलब्ध", "सोमवार", "मंगलवार", "बुधवार", "गुरुवार",
            "शुक्रवार", "शनिवार", "रविवार",
            "ಅಪಾಯಿಂಟ್", "ಬುಕ್", "ತೋರಿಸ", "ಸ್ಲಾಟ್",
        )):
            intent, conf = Intent.SCHEDULE_APPOINTMENT.value, 0.92
        elif any(k in low for k in ("insurance", "cashless", "mediclaim", "बीमा", "इंश्योरेंस")):
            intent, conf = Intent.INSURANCE_VERIFICATION.value, 0.90
        elif any(k in low for k in (
            "hours", "timing", "timings", "opening", "closing", "open", "address", "located",
            "where are you", "parking", "doctors", "providers", "specialties",
            "कितने बजे खुल", "कब खुल", "कब बंद", "अस्पताल का समय", "टाइमिंग", "पता", "कहाँ", "कहां",
            "ಓಪನ್", "ಯಾವಾಗ", "ಸಮಯ", "ಟೈಮಿಂಗ್", "ಆಸ್ಪತ್ರೆ", "ವೈದ್ಯರು",
        )):
            intent, conf = Intent.HOURS_LOCATION.value, 0.90
        else:
            return

        self._emit(
            ev.IntentClassified(
                t=time.monotonic(),
                intent=intent,
                confidence=conf,
                latency_ms=0.0,
            )
        )

    async def aclose(self) -> None:
        return


class SafeCartesiaTTS(CartesiaTTS):
    """CartesiaTTS with per-turn context versioning, Sonic-3 speed control, and Indic language tags."""

    def __init__(self, *args, speed: float | None = None, **kwargs) -> None:
        kwargs.setdefault("model", os.getenv("CARTESIA_TTS_MODEL", "sonic-3"))
        super().__init__(*args, **kwargs)
        raw_speed = speed if speed is not None else float(os.getenv("CARTESIA_TTS_SPEED", "1.04"))
        self._speed = max(0.6, min(1.5, float(raw_speed)))
        self._utt_epoch: dict[str, int] = {}
        self._open_utts: set[str] = set()
        self._active_ctx: dict[str, str] = {}
        self._ctx_to_utt: dict[str, str] = {}
        self._notify_error = None

    async def _send_cartesia(self, ctx_id: str, text: str, *, final: bool) -> None:
        if self._ws is None:
            return
        if not text and not final:
            return
        self._active.add(ctx_id)
        if _HAS_KANNADA.search(text):
            lang = "kn"
        elif _HAS_TAMIL.search(text):
            lang = "ta"
        elif _HAS_TELUGU.search(text):
            lang = "te"
        elif _HAS_DEVANAGARI.search(text) or style_corpus.looks_hinglish(text):
            lang = "hi"
        else:
            lang = "en"
        message: dict[str, Any] = {
            "transcript": text,
            "continue": not final,
            "context_id": ctx_id,
            "model_id": self._model,
            "language": lang,
            "voice": {"mode": "id", "id": self._voice_id},
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": self._sample_rate,
            },
            "add_timestamps": False,
        }
        if "sonic-3" in self._model:
            message["generation_config"] = {"speed": self._speed, "emotion": "content"}
        self._pending.setdefault(ctx_id, []).append(message)
        try:
            await self._ws.send(json.dumps(message))
        except websockets.ConnectionClosed as exc:
            self._ws = None
            await self._reconnect(str(exc))
            return
        if final:
            logger.info("TTS  ▶ synthesis flushed for utterance")

    async def speak(self, utterance_id: str, text: str, *, final: bool) -> None:
        has_text = bool(text.strip())
        if not has_text:
            if not final or utterance_id not in self._open_utts:
                return
            ctx_id = self._active_ctx[utterance_id]
            self._open_utts.discard(utterance_id)
            await self._send_cartesia(ctx_id, text, final=True)
            return

        if utterance_id not in self._open_utts:
            epoch = self._utt_epoch.get(utterance_id, 0)
            self._utt_epoch[utterance_id] = epoch + 1
            ctx_id = f"{utterance_id}--c{epoch}"
            self._active_ctx[utterance_id] = ctx_id
            self._ctx_to_utt[ctx_id] = utterance_id
            self._open_utts.add(utterance_id)
        else:
            ctx_id = self._active_ctx[utterance_id]

        if final:
            self._open_utts.discard(utterance_id)
        await self._send_cartesia(ctx_id, text, final=final)

    async def cancel(self, utterance_id: str) -> None:
        self._open_utts.discard(utterance_id)
        ctx_id = self._active_ctx.pop(utterance_id, None)
        if ctx_id:
            self._active.discard(ctx_id)
            self._pending.pop(ctx_id, None)
            if self._ws is not None:
                with contextlib.suppress(Exception):
                    await self._ws.send(json.dumps({"context_id": ctx_id, "cancel": True}))
        await self._clear_playback(utterance_id)

    async def _handle(self, message: dict) -> None:
        kind = message.get("type")
        ctx_id = message.get("context_id") or ""
        utt_id = self._ctx_to_utt.get(ctx_id, ctx_id)

        if kind == "chunk":
            if ctx_id not in self._active:
                return
            import base64
            await self._play(utt_id, base64.b64decode(message["data"]))
            return

        if kind == "done":
            self._active.discard(ctx_id)
            self._pending.pop(ctx_id, None)
            self._ctx_to_utt.pop(ctx_id, None)
            # Only close playback when no newer tool-continuation epoch has started on utt_id.
            if self._active_ctx.get(utt_id) == ctx_id:
                self._active_ctx.pop(utt_id, None)
                await self._end_utterance(utt_id)
            return

        if kind == "error":
            detail = message.get("error") or message.get("message") or message
            if ctx_id not in self._active:
                await self._clear_playback(utt_id)
                return
            logger.error(f"[tts] cartesia error: {detail}")
            self._active.discard(ctx_id)
            self._pending.pop(ctx_id, None)
            self._emit(ev.ProviderDegraded(t=time.monotonic(), provider="tts", reason=str(detail)))
            await self._clear_playback(utt_id)
            if self._notify_error is not None:
                self._notify_error(utt_id, str(detail))


# ---------------------------------------------------------------------------
# Expressive Multilingual Neural TTS + Local macOS `say` (24 kHz linear16 PCM)
# ---------------------------------------------------------------------------


class DeepgramAuraTTS:
    """Streaming Deepgram Aura-2 TTS over WebSocket (24 kHz PCM) with inline Indic neural support."""

    SPEAK_URL = "wss://api.deepgram.com/v1/speak"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        emit,
        play,
        end_utterance,
        clear_playback,
        indic_tts: "EdgeNeuralTTS | None" = None,
        backup_say: "MacSayTTS | None" = None,
        sample_rate: int = OUTPUT_SAMPLE_RATE,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._emit = emit
        self._play = play
        self._end_utterance = end_utterance
        self._clear_playback = clear_playback
        self._indic_tts = indic_tts
        self._backup = backup_say
        self._sample_rate = sample_rate
        self._ws: websockets.ClientConnection | None = None
        self._recv_task: asyncio.Task | None = None
        self._send_task: asyncio.Task | None = None
        self._queue: asyncio.Queue[tuple[str, str, bool]] = asyncio.Queue()
        self._pending_flushes: collections.deque[str | None] = collections.deque()
        self._barrier_waiter: asyncio.Future[None] | None = None
        self._recv_utt: str | None = None
        self._dg_has_pending_text = False
        self._clearing = False
        self._cancelled: set[str] = set()
        self._closing = False
        self._notify_error = None

    def _ws_url(self) -> str:
        params = urllib.parse.urlencode({
            "model": self._model,
            "encoding": "linear16",
            "sample_rate": str(self._sample_rate),
        })
        return f"{self.SPEAK_URL}?{params}"

    async def _connect_ws(self) -> None:
        self._ws = await websockets.connect(
            self._ws_url(),
            additional_headers={"Authorization": f"Token {self._api_key}"},
            ping_interval=15.0,
            ping_timeout=10.0,
        )
        self._recv_task = asyncio.create_task(self._receive_loop(), name="dg-tts-recv")

    async def start(self) -> None:
        await self._connect_ws()
        self._send_task = asyncio.create_task(self._sender_loop(), name="dg-tts-send")
        logger.info(f"[tts] Deepgram Aura streaming ready (model={self._model}, {self._sample_rate} Hz)")

    async def _ensure_connected(self) -> None:
        if self._ws is not None:
            return
        await self._connect_ws()

    async def _receive_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if self._closing:
                    return
                if isinstance(raw, bytes):
                    utt = self._recv_utt
                    if utt and utt not in self._cancelled and not self._clearing:
                        await self._play(utt, raw)
                    continue
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "Cleared":
                    self._clearing = False
                elif kind == "Flushed":
                    utt = self._pending_flushes.popleft() if self._pending_flushes else None
                    if utt is None:
                        if self._barrier_waiter and not self._barrier_waiter.done():
                            self._barrier_waiter.set_result(None)
                    elif utt not in self._cancelled:
                        await self._end_utterance(utt)
                elif kind == "Warning":
                    logger.debug(f"[tts] deepgram warning: {msg.get('description') or msg}")
                elif kind == "Error":
                    logger.error(f"[tts] deepgram error: {msg}")
                    if self._notify_error and self._recv_utt:
                        self._notify_error(self._recv_utt, str(msg))
                    self._emit(ev.ProviderDegraded(t=time.monotonic(), provider="tts", reason=str(msg)))
        except asyncio.CancelledError:
            raise
        except websockets.ConnectionClosed as exc:
            if not self._closing:
                logger.warning(f"[tts] deepgram connection closed ({exc})")
                self._ws = None
                if self._barrier_waiter and not self._barrier_waiter.done():
                    self._barrier_waiter.set_result(None)
        except Exception as exc:  # noqa: BLE001
            if not self._closing:
                logger.warning(f"[tts] deepgram receive error ({exc})")
                self._ws = None

    @staticmethod
    def _has_indic_script(text: str) -> bool:
        return bool(
            _HAS_DEVANAGARI.search(text)
            or _HAS_KANNADA.search(text)
            or _HAS_TAMIL.search(text)
            or _HAS_TELUGU.search(text)
        )

    async def _flush_for_indic(self) -> None:
        if not self._dg_has_pending_text or self._ws is None:
            return
        self._dg_has_pending_text = False
        loop = asyncio.get_running_loop()
        self._barrier_waiter = loop.create_future()
        self._pending_flushes.append(None)
        try:
            await self._ws.send(json.dumps({"type": "Flush"}))
            await asyncio.wait_for(self._barrier_waiter, timeout=4.0)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._barrier_waiter = None

    async def _speak_indic(self, utterance_id: str, text: str) -> None:
        clean = re.sub(r"\*+", "", text).strip()
        if not clean or utterance_id in self._cancelled:
            return
        if self._indic_tts is not None and edge_tts is not None and av is not None:
            try:
                ok = await self._indic_tts._stream_edge(utterance_id, clean)
                if ok:
                    return
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[tts] Indic neural chunk failed ({exc})")
        if self._backup is not None and utterance_id not in self._cancelled:
            pcm = await self._backup._synthesize(clean)
            if pcm and utterance_id not in self._cancelled:
                await self._play(utterance_id, pcm)

    async def _sender_loop(self) -> None:
        while not self._closing:
            utterance_id, text, final = await self._queue.get()
            if utterance_id in self._cancelled:
                continue
            clean = re.sub(r"\*+", "", text or "").strip()
            if not clean:
                if final:
                    if self._dg_has_pending_text and self._ws is not None:
                        self._dg_has_pending_text = False
                        self._pending_flushes.append(utterance_id)
                        with contextlib.suppress(Exception):
                            await self._ws.send(json.dumps({"type": "Flush"}))
                    elif utterance_id not in self._cancelled:
                        await self._end_utterance(utterance_id)
                continue

            if self._has_indic_script(clean):
                await self._flush_for_indic()
                await self._speak_indic(utterance_id, clean)
                if final and utterance_id not in self._cancelled:
                    await self._end_utterance(utterance_id)
                continue

            try:
                await self._ensure_connected()
                assert self._ws is not None
                self._clearing = False
                self._recv_utt = utterance_id
                self._dg_has_pending_text = True
                await self._ws.send(json.dumps({"type": "Speak", "text": clean + " "}))
                if final:
                    self._dg_has_pending_text = False
                    self._pending_flushes.append(utterance_id)
                    await self._ws.send(json.dumps({"type": "Flush"}))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[tts] Deepgram send error ({exc}); using fallback voice for turn")
                self._ws = None
                self._dg_has_pending_text = False
                await self._speak_indic(utterance_id, clean)
                if final and utterance_id not in self._cancelled:
                    await self._end_utterance(utterance_id)

    async def speak(self, utterance_id: str, text: str, *, final: bool) -> None:
        if utterance_id in self._cancelled:
            return
        if not text.strip() and not final:
            return
        await self._queue.put((utterance_id, text, final))

    async def cancel(self, utterance_id: str) -> None:
        self._cancelled.add(utterance_id)
        if self._indic_tts is not None:
            self._indic_tts._cancelled.add(utterance_id)
        self._pending_flushes = collections.deque(u for u in self._pending_flushes if u != utterance_id)
        if self._recv_utt == utterance_id or self._dg_has_pending_text:
            self._clearing = True
            self._dg_has_pending_text = False
            if self._barrier_waiter and not self._barrier_waiter.done():
                self._barrier_waiter.set_result(None)
            if self._ws is not None:
                with contextlib.suppress(Exception):
                    await self._ws.send(json.dumps({"type": "Clear"}))
        await self._clear_playback(utterance_id)

    async def aclose(self) -> None:
        self._closing = True
        for task in (self._send_task, self._recv_task):
            if task is not None and not task.done():
                task.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.send(json.dumps({"type": "Close"}))
                await self._ws.close()
            self._ws = None


class EdgeNeuralTTS:
    """Streaming bilingual Indian English + Hindi neural TTS (Neerja & Swara)."""

    def __init__(self, *, play, end_utterance, clear_playback, backup_say: MacSayTTS) -> None:
        self._play = play
        self._end_utterance = end_utterance
        self._clear_playback = clear_playback
        self._backup = backup_say
        self._cancelled: set[str] = set()
        self._queue: asyncio.Queue[tuple[str, str, bool]] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._closing = False

    async def start(self) -> None:
        if edge_tts is None or av is None:
            raise RuntimeError("edge-tts/av unavailable")
        self._worker = asyncio.create_task(self._run(), name="edge-neural-tts")
        logger.info(
            f"[tts] Neural Indian/Hindi voice active ({EDGE_VOICE_EN} rate={EDGE_RATE}, hi={EDGE_VOICE_HI}, {OUTPUT_SAMPLE_RATE} Hz)"
        )

    async def speak(self, utterance_id: str, text: str, *, final: bool) -> None:
        if not text.strip() and not final:
            return
        await self._queue.put((utterance_id, text, final))

    async def cancel(self, utterance_id: str) -> None:
        self._cancelled.add(utterance_id)
        await self._clear_playback(utterance_id)

    async def _stream_edge(self, utterance_id: str, text: str) -> bool:
        assert edge_tts is not None and av is not None
        if _HAS_KANNADA.search(text):
            voice, rate = EDGE_VOICE_KN, EDGE_RATE_HI
        elif _HAS_TAMIL.search(text):
            voice, rate = EDGE_VOICE_TA, EDGE_RATE_HI
        elif _HAS_TELUGU.search(text):
            voice, rate = EDGE_VOICE_TE, EDGE_RATE_HI
        elif _HAS_DEVANAGARI.search(text):
            voice, rate = EDGE_VOICE_HI, EDGE_RATE_HI
        else:
            voice, rate = EDGE_VOICE_EN, EDGE_RATE
        comm = edge_tts.Communicate(text, voice, rate=rate)
        codec = av.CodecContext.create("mp3", "r")
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=OUTPUT_SAMPLE_RATE)
        buf = bytearray()
        emitted_any = False
        async for chunk in comm.stream():
            if utterance_id in self._cancelled or self._closing:
                return emitted_any
            if chunk["type"] != "audio":
                continue
            for pkt in codec.parse(chunk["data"]):
                for frame in codec.decode(pkt):
                    for rf in resampler.resample(frame):
                        buf.extend(bytes(rf.planes[0]))
            while len(buf) >= 3840:  # ~80 ms frames for smooth first audio
                emitted_any = True
                await self._play(utterance_id, bytes(buf[:3840]))
                del buf[:3840]
        for pkt in codec.parse(b""):
            for frame in codec.decode(pkt):
                for rf in resampler.resample(frame):
                    buf.extend(bytes(rf.planes[0]))
        for frame in codec.decode(None):
            for rf in resampler.resample(frame):
                buf.extend(bytes(rf.planes[0]))
        for rf in resampler.resample(None):
            buf.extend(bytes(rf.planes[0]))
        if buf and utterance_id not in self._cancelled and not self._closing:
            emitted_any = True
            await self._play(utterance_id, bytes(buf))
        return emitted_any

    async def _run(self) -> None:
        while not self._closing:
            utterance_id, text, final = await self._queue.get()
            if utterance_id in self._cancelled:
                continue
            clean = re.sub(r"\*+", "", text).strip()
            if clean:
                try:
                    ok = await self._stream_edge(utterance_id, clean)
                    if not ok and utterance_id not in self._cancelled:
                        pcm = await self._backup._synthesize(clean)
                        if pcm and utterance_id not in self._cancelled:
                            await self._play(utterance_id, pcm)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[tts] Neural TTS stream failed ({exc}); using offline macOS say")
                    if utterance_id not in self._cancelled:
                        pcm = await self._backup._synthesize(clean)
                        if pcm and utterance_id not in self._cancelled:
                            await self._play(utterance_id, pcm)
            if final and utterance_id not in self._cancelled:
                await self._end_utterance(utterance_id)

    async def aclose(self) -> None:
        self._closing = True
        if self._worker is not None:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker


class MacSayTTS:
    """Offline macOS ``say`` TTS producing 24 kHz 16-bit mono PCM (Indian EN + Hindi)."""

    def __init__(self, *, voice: str, play, end_utterance, clear_playback) -> None:
        self._voice = voice
        self._play = play
        self._end_utterance = end_utterance
        self._clear_playback = clear_playback
        self._cancelled: set[str] = set()
        self._queue: asyncio.Queue[tuple[str, str, bool]] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._active_proc: asyncio.subprocess.Process | None = None
        self._closing = False

    async def start(self) -> None:
        self._worker = asyncio.create_task(self._run(), name="mac-say-tts")
        logger.info(f"[tts] macOS say ready (en={self._voice}, hi={SAY_VOICE_HI}, rate={SAY_RATE}, {OUTPUT_SAMPLE_RATE} Hz)")

    async def speak(self, utterance_id: str, text: str, *, final: bool) -> None:
        if not text.strip() and not final:
            return
        await self._queue.put((utterance_id, text, final))

    async def cancel(self, utterance_id: str) -> None:
        self._cancelled.add(utterance_id)
        if self._active_proc is not None and self._active_proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._active_proc.kill()
        await self._clear_playback(utterance_id)

    async def _synthesize(self, text: str) -> bytes:
        clean = re.sub(r"\*+", "", text).strip()
        if not clean:
            return b""
        voice = SAY_VOICE_HI if _HAS_DEVANAGARI.search(clean) else self._voice
        with tempfile.NamedTemporaryFile(suffix=".txt", mode="w", delete=False) as tf:
            tf.write(clean)
            txt_path = tf.name
        wav_path = txt_path + ".wav"
        try:
            cmd = [
                "/usr/bin/say",
                "-v",
                voice,
                "-r",
                str(SAY_RATE),
                "-f",
                txt_path,
                "-o",
                wav_path,
                f"--data-format=LEI16@{OUTPUT_SAMPLE_RATE}",
                "--file-format=WAVE",
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            self._active_proc = proc
            _, stderr = await proc.communicate()
            self._active_proc = None
            if proc.returncode != 0:
                logger.warning(f"[tts] say failed ({proc.returncode}): {stderr.decode().strip()}")
                return b""
            with wave.open(wav_path, "rb") as wf:
                return wf.readframes(wf.getnframes())
        finally:
            self._active_proc = None
            with contextlib.suppress(OSError):
                os.unlink(txt_path)
            with contextlib.suppress(OSError):
                os.unlink(wav_path)

    async def _run(self) -> None:
        while not self._closing:
            utterance_id, text, final = await self._queue.get()
            if utterance_id in self._cancelled:
                continue
            if text.strip():
                pcm = await self._synthesize(text)
                if utterance_id in self._cancelled:
                    continue
                if pcm:
                    await self._play(utterance_id, pcm)
            if final and utterance_id not in self._cancelled:
                await self._end_utterance(utterance_id)

    async def aclose(self) -> None:
        self._closing = True
        if self._active_proc is not None and self._active_proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._active_proc.kill()
        if self._worker is not None:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker


# ---------------------------------------------------------------------------
# Deepgram Nova-3 Bilingual STT (English + Hindi + Hinglish streaming)
# ---------------------------------------------------------------------------


_DEEPGRAM_CLINIC_KEYTERMS = (
    tenant.SAHAY_HOSPITAL_NAME,
    tenant.SAHAY_ASSISTANT_NAME,
    "Ananya Rao",
    "Meera Kulkarni",
    "Vikram Menon",
    "Arjun Patel",
    "Nandini Shetty",
    "General Medicine",
    "general physician",
    "Cardiology",
    "Orthopaedics",
    "Paediatrics",
    "appointment",
    "timings",
    "hospital",
    "open",
    "OPD",
    "stomach pain",
    "headache",
    "fever",
    "checkup",
    "tomorrow",
    "Kannada",
    "Hindi",
    "English",
    "Dolo",
    "Shilpa",
    "Vashisht",
)


class DeepgramBilingualSTT(DeepgramSTT):
    """Streaming Deepgram Nova-3 multi-language STT with hospital/Indian keyterm boosting."""

    def __init__(
        self,
        api_key: str,
        emit,
        *,
        on_partial=None,
        model: str = DEEPGRAM_MODEL,
        language: str = DEEPGRAM_LANGUAGE,
        keyterms: tuple[str, ...] = _DEEPGRAM_CLINIC_KEYTERMS,
        sample_rate: int = INPUT_SAMPLE_RATE,
        short_answer=None,
    ) -> None:
        super().__init__(
            api_key,
            emit,
            on_partial=on_partial,
            model=model,
            language=language,
            sample_rate=sample_rate,
            short_answer=short_answer,
        )
        self._params["endpointing"] = "350"
        self._params["utterance_end_ms"] = "1000"
        self._keyterms = tuple(k for k in keyterms if k)

    async def _default_connect(self):
        pairs = list(self._params.items())
        if str(self._params.get("model", "")).startswith("nova-3"):
            for term in self._keyterms:
                pairs.append(("keyterm", term))
        url = f"{DEEPGRAM_URL}?{urllib.parse.urlencode(pairs)}"
        return await websockets.connect(
            url, additional_headers={"Authorization": f"Token {self._api_key}"}
        )

    async def start(self) -> None:
        self._ws = await self._default_connect()
        self._start_loops()
        logger.info(
            f"[stt] deepgram connected (model={self._params['model']}, "
            f"lang={self._params['language']}, {self._sample_rate} Hz)"
        )

    def on_speech_started(self) -> None:
        return

    def on_speech_stopped(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _send_finalize() -> None:
            with contextlib.suppress(Exception):
                await ws.send(json.dumps({"type": "Finalize"}))

        loop.create_task(_send_finalize(), name="dg-finalize")


# ---------------------------------------------------------------------------
# Cartesia streaming STT Adapter (ink-whisper over wss://api.cartesia.ai/stt/websocket)
# ---------------------------------------------------------------------------


CARTESIA_STT_URL = "wss://api.cartesia.ai/stt/websocket"
CARTESIA_STT_VERSION = "2025-04-16"


class CartesiaSTT:
    """Real-time Cartesia ``ink-whisper`` WebSocket STT adapter."""

    KEEPALIVE_INTERVAL_S = 20.0
    RECONNECT_BACKOFF_S = (0.25, 0.5, 1.0)

    def __init__(
        self,
        api_key: str,
        emit,
        *,
        on_partial=None,
        model: str = "ink-whisper",
        language: str = "",
        sample_rate: int = INPUT_SAMPLE_RATE,
    ) -> None:
        self._api_key = api_key
        self._emit = emit
        self._on_partial = on_partial
        self._model = model
        self._language = language or os.getenv("CARTESIA_STT_LANGUAGE", "").strip()
        self._sample_rate = sample_rate
        self._ws: websockets.ClientConnection | None = None
        self._task: asyncio.Task | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._finalize_task: asyncio.Task | None = None
        self._flush_fallback_task: asyncio.Task | None = None
        self._last_send = 0.0
        self._speaking = False
        self._awaiting_flush = False
        self._last_partial = ""
        self._segments: list[str] = []
        self._grace_task: asyncio.Task | None = None
        self._breaker = CircuitBreaker("stt", threshold=3, cooldown_s=5.0)
        self._reconnecting = False
        self._closing = False

    async def _connect(self):
        query: dict[str, str] = {
            "model": self._model,
            "encoding": "pcm_s16le",
            "sample_rate": str(self._sample_rate),
        }
        if self._language:
            query["language"] = self._language
        params = urllib.parse.urlencode(query)
        return await websockets.connect(
            f"{CARTESIA_STT_URL}?{params}",
            additional_headers={
                "Cartesia-Version": CARTESIA_STT_VERSION,
                "X-API-Key": self._api_key,
            },
        )

    async def start(self) -> None:
        self._ws = await self._connect()
        self._start_loops()
        logger.info(
            f"[stt] cartesia connected (model={self._model}, {self._sample_rate} Hz)"
        )

    def _start_loops(self) -> None:
        self._last_send = time.monotonic()
        self._task = asyncio.create_task(self._receive_loop(), name="cartesia-stt-recv")
        self._keepalive_task = asyncio.create_task(
            self._keepalive_loop(), name="cartesia-stt-keepalive"
        )

    def _schedule_reconnect(self, reason: str) -> None:
        if self._reconnecting or self._closing:
            return
        self._reconnecting = True
        asyncio.create_task(self._reconnect(reason), name="cartesia-stt-reconnect")

    async def _reconnect(self, reason: str) -> None:
        self._emit(ev.ProviderDegraded(t=time.monotonic(), provider="stt", reason=reason))
        try:
            for delay in self.RECONNECT_BACKOFF_S:
                if self._closing or not self._breaker.allow(time.monotonic()):
                    break
                await asyncio.sleep(delay)
                if self._closing:
                    return
                try:
                    ws = await self._connect()
                except Exception as exc:  # noqa: BLE001
                    self._breaker.record_failure(time.monotonic())
                    logger.warning(f"[stt] cartesia reconnect failed: {exc}")
                    continue
                self._breaker.record_success()
                self._ws = ws
                if self._keepalive_task is not None:
                    self._keepalive_task.cancel()
                self._start_loops()
                logger.info("[stt] cartesia reconnected")
                self._emit(ev.ProviderRecovered(t=time.monotonic(), provider="stt"))
                return
            logger.error("[stt] cartesia STT is gone; the call can no longer hear")
            self._emit(
                ev.ProviderDegraded(
                    t=time.monotonic(), provider="stt", reason=reason, fatal=True
                )
            )
        finally:
            self._reconnecting = False

    async def send_audio(self, pcm: bytes) -> None:
        if self._ws is None or self._closing or not pcm:
            return
        try:
            await self._ws.send(pcm)
            self._last_send = time.monotonic()
        except websockets.ConnectionClosed:
            self._ws = None
            self._schedule_reconnect("closed")

    _MID_DATE_OR_NAME_RE = re.compile(
        r"(?:,\s*$|\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
        r"year\s+is|name\s+is|born\s+on|\d{1,2}(?:st|nd|rd|th)?)$)",
        re.I,
    )

    def on_speech_started(self) -> None:
        self._speaking = True
        for attr in ("_grace_task", "_finalize_task", "_flush_fallback_task"):
            task = getattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
            setattr(self, attr, None)

    def on_speech_stopped(self) -> None:
        self._speaking = False
        if self._finalize_task is not None and not self._finalize_task.done():
            self._finalize_task.cancel()
        snapshot = " ".join([*self._segments, self._last_partial]).strip()
        unfinished = bool(snapshot and (looks_unfinished(snapshot) or self._MID_DATE_OR_NAME_RE.search(snapshot)))
        delay_s = 0.60 if unfinished else 0.12
        self._awaiting_flush = True
        self._finalize_task = asyncio.create_task(
            self._delayed_finalize(delay_s), name="cartesia-stt-finalize-delay"
        )

    async def _delayed_finalize(self, delay_s: float) -> None:
        try:
            await asyncio.sleep(delay_s)
        except asyncio.CancelledError:
            return
        if self._speaking or self._closing:
            return
        ws = self._ws
        if ws is not None:
            await self._send_finalize(ws)
        if self._flush_fallback_task is not None and not self._flush_fallback_task.done():
            self._flush_fallback_task.cancel()
        self._flush_fallback_task = asyncio.create_task(
            self._flush_timeout(), name="cartesia-stt-flush-timeout"
        )

    async def _send_finalize(self, ws) -> None:
        with contextlib.suppress(Exception):
            await ws.send("finalize")
            self._last_send = time.monotonic()

    async def _flush_timeout(self) -> None:
        try:
            await asyncio.sleep(2.4)
        except asyncio.CancelledError:
            return
        self._awaiting_flush = False
        self._finish_segments()

    async def _keepalive_loop(self) -> None:
        silence = b"\x00" * (self._sample_rate // 10 * 2)  # 100 ms silence
        try:
            while not self._closing:
                ws = self._ws
                if ws is None:
                    return
                idle = time.monotonic() - self._last_send
                if idle < self.KEEPALIVE_INTERVAL_S:
                    await asyncio.sleep(self.KEEPALIVE_INTERVAL_S - idle)
                    continue
                try:
                    await ws.send(silence)
                    self._last_send = time.monotonic()
                except websockets.ConnectionClosed:
                    self._ws = None
                    self._schedule_reconnect("closed")
                    return
        except asyncio.CancelledError:
            raise

    async def _receive_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    continue
                self._handle(json.loads(raw))
        except websockets.ConnectionClosed as exc:
            if not self._closing:
                logger.warning(f"[stt] cartesia connection closed: {exc}")
                self._ws = None
                self._schedule_reconnect(str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not self._closing:
                logger.error(f"[stt] cartesia receive error: {exc}")
                self._ws = None
                self._schedule_reconnect(str(exc))

    def _finish_segments(self) -> None:
        if self._speaking or self._closing or not self._segments or self._grace_task is not None:
            return
        text = " ".join(self._segments)
        delay = 0.0 if detect_emergency(text) or voice_dialogue.HUMAN_REQUEST.search(text) else grace_seconds(text)
        if delay:
            self._grace_task = asyncio.create_task(self._finish_after_grace(delay), name="cartesia-endpoint-grace")
        else:
            self._flush_segments()

    async def _finish_after_grace(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._grace_task = None
        self._flush_segments()

    def _flush_segments(self) -> None:
        if self._speaking:
            return
        text = " ".join(self._segments).strip()
        self._segments.clear()
        self._last_partial = ""
        if text:
            logger.info(f"[stt] final ({len(text)} characters)")
            self._emit(ev.FinalTranscript(t=time.monotonic(), text=text, confidence=None))

    def _handle(self, message: dict) -> None:
        kind = message.get("type")
        now = time.monotonic()
        if kind == "flush_done":
            if self._flush_fallback_task is not None and not self._flush_fallback_task.done():
                self._flush_fallback_task.cancel()
                self._flush_fallback_task = None
            self._awaiting_flush = False
            self._finish_segments()
            return

        if kind == "error":
            logger.error(f"[stt] cartesia error: {message}")
            return

        if kind != "transcript":
            return

        text = (message.get("text") or "").strip()
        if not text:
            return

        self._last_partial = text
        if not message.get("is_final"):
            self._emit(ev.PartialTranscript(t=now, text=text))
            if self._on_partial:
                self._on_partial(text, now)
            return

        self._segments.append(text)
        if self._grace_task is not None:
            self._grace_task.cancel()
            self._grace_task = None
        if not self._speaking and not self._awaiting_flush:
            self._finish_segments()

    async def aclose(self) -> None:
        self._closing = True
        for task in (self._grace_task, self._finalize_task, self._flush_fallback_task, self._keepalive_task, self._task):
            if task is not None and not task.done():
                task.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.send("done")
                await self._ws.close()
            self._ws = None


_CARTESIA_BLOCKED_UNTIL: dict[str, float] = {}
_CARTESIA_PREFERRED_KEY: str | None = None


def _cartesia_keys(primary: str | None = None) -> list[str]:
    raw = ",".join(part for part in (primary or "", os.getenv("CARTESIA_API_KEYS", "")) if part)
    keys: list[str] = []
    for item in re.split(r"[\s,]+", raw.strip()):
        token = item.strip().strip("\"'")
        if token and token not in keys:
            keys.append(token)
    return keys


def _cartesia_blocked(api_key: str) -> bool:
    return time.monotonic() < _CARTESIA_BLOCKED_UNTIL.get(api_key, 0.0)


def _mark_cartesia_blocked(api_key: str, error: Exception | str) -> None:
    detail = str(error).lower()
    if any(message in detail for message in ("401", "402", "403", "ran out of credits", "insufficient credits")):
        _CARTESIA_BLOCKED_UNTIL[api_key] = time.monotonic() + 60.0


class ResilientTTS:
    """Use a fallback voice if Cartesia cannot start or a reply never produces audio."""

    FIRST_AUDIO_TIMEOUT_S = 3.0

    def __init__(self, primary: SafeCartesiaTTS | None, *fallback_factories) -> None:
        self._primary = primary
        self._fallbacks = collections.deque(fallback_factories)
        self._active: Any = primary
        self._watchdogs: dict[str, asyncio.Task] = {}
        self._heard: set[str] = set()
        self._interrupted: set[str] = set()
        self._pending_text: dict[str, list[str]] = {}
        self._provider_errors: dict[str, asyncio.Event] = {}
        self._monitored: Any = None
        if primary is not None:
            self._watch_adapter(primary)

    def _watch_adapter(self, adapter) -> None:
        self._monitored = adapter
        original_play = adapter._play
        original_end = adapter._end_utterance

        async def play(utterance_id: str, pcm: bytes) -> None:
            if self._active is adapter and pcm:
                self._heard.add(utterance_id)
                self._pending_text.pop(utterance_id, None)
                self._provider_errors.pop(utterance_id, None)
                self._cancel_watchdog(utterance_id)
                await original_play(utterance_id, pcm)

        async def end(utterance_id: str) -> None:
            if self._active is adapter and utterance_id not in self._watchdogs:
                self._heard.discard(utterance_id)
                await original_end(utterance_id)

        def provider_error(utterance_id: str, detail: str) -> None:
            if isinstance(adapter, SafeCartesiaTTS):
                _mark_cartesia_blocked(adapter._api_key, detail)
            if self._active is adapter and (failed := self._provider_errors.get(utterance_id)) is not None:
                failed.set()

        adapter._play = play
        adapter._end_utterance = end
        adapter._notify_error = provider_error

    def _activate_fallback(self, adapter) -> None:
        self._active = adapter
        self._monitored = None
        if isinstance(adapter, (SafeCartesiaTTS, DeepgramAuraTTS)):
            self._watch_adapter(adapter)

    async def _start_fallback(self):
        while self._fallbacks:
            candidate = self._fallbacks.popleft()()
            if isinstance(candidate, SafeCartesiaTTS) and _cartesia_blocked(candidate._api_key):
                with contextlib.suppress(Exception):
                    await candidate.aclose()
                continue
            try:
                await candidate.start()
                return candidate
            except asyncio.CancelledError:
                await candidate.aclose()
                raise
            except Exception as exc:  # noqa: BLE001
                if isinstance(candidate, SafeCartesiaTTS):
                    _mark_cartesia_blocked(candidate._api_key, exc)
                logger.warning(f"[tts] fallback unavailable ({type(exc).__name__})")
                with contextlib.suppress(Exception):
                    await candidate.aclose()
        raise RuntimeError("No fallback TTS adapter could start")

    async def start(self) -> None:
        if self._primary is not None and not (
            isinstance(self._primary, SafeCartesiaTTS) and _cartesia_blocked(self._primary._api_key)
        ):
            try:
                await self._primary.start()
                return
            except Exception as exc:  # noqa: BLE001
                if isinstance(self._primary, SafeCartesiaTTS):
                    _mark_cartesia_blocked(self._primary._api_key, exc)
                logger.warning(f"[tts] Primary TTS unavailable ({type(exc).__name__}); switching voice")
                with contextlib.suppress(Exception):
                    await self._primary.aclose()
        self._activate_fallback(await self._start_fallback())

    def _cancel_watchdog(self, utterance_id: str) -> None:
        task = self._watchdogs.pop(utterance_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _recover_silent_reply(self, adapter, utterance_id: str, text: str, failed: asyncio.Event) -> None:
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(failed.wait(), self.FIRST_AUDIO_TIMEOUT_S)
            self._provider_errors.pop(utterance_id, None)
            # Once recovery starts, suppress late audio from the failed context.
            self._active = None
            logger.warning("[tts] Cartesia produced no audio; switching voice for the current call")
            with contextlib.suppress(Exception):
                await asyncio.wait_for(adapter.cancel(utterance_id), timeout=0.5)
            if adapter is not self._primary:
                await adapter.aclose()
            fallback = await self._start_fallback()
            self._activate_fallback(fallback)
            self._watchdogs.pop(utterance_id, None)
            if utterance_id not in self._interrupted:
                await self.speak(utterance_id, text, final=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            adapter._emit(ev.ProviderDegraded(t=time.monotonic(), provider="tts",
                                              reason="no_audio_from_speech_provider", fatal=True))
        finally:
            self._interrupted.discard(utterance_id)
            if self._watchdogs.get(utterance_id) is asyncio.current_task():
                self._watchdogs.pop(utterance_id, None)

    async def speak(self, utterance_id: str, text: str, *, final: bool) -> None:
        adapter = self._active
        if adapter is None:
            return
        if adapter is self._monitored and utterance_id not in self._heard:
            if text.strip():
                self._pending_text.setdefault(utterance_id, []).append(text)
                self._provider_errors.setdefault(utterance_id, asyncio.Event())
            if final and (pending := self._pending_text.pop(utterance_id, None)):
                self._cancel_watchdog(utterance_id)
                self._watchdogs[utterance_id] = asyncio.create_task(
                    self._recover_silent_reply(adapter, utterance_id, " ".join(pending),
                                               self._provider_errors[utterance_id]),
                    name=f"tts-first-audio-{utterance_id}",
                )
        await adapter.speak(utterance_id, text, final=final)

    async def cancel(self, utterance_id: str) -> None:
        recovering = self._active is None and utterance_id in self._watchdogs
        if not recovering:
            self._cancel_watchdog(utterance_id)
        self._pending_text.pop(utterance_id, None)
        self._provider_errors.pop(utterance_id, None)
        self._heard.discard(utterance_id)
        if self._active is not None:
            await self._active.cancel(utterance_id)
        if recovering:
            self._interrupted.add(utterance_id)

    async def aclose(self) -> None:
        pending = tuple(self._watchdogs.values())
        for utterance_id in tuple(self._watchdogs):
            self._cancel_watchdog(utterance_id)
        await asyncio.gather(*pending, return_exceptions=True)
        if self._primary is not None and self._primary is not self._active:
            await self._primary.aclose()
        if self._active is not None:
            await self._active.aclose()


class ResilientSTT:
    """Use Deepgram Nova-3 (EN+HI) first, then Cartesia, Groq Whisper, or local Whisper."""

    def __init__(self, primary: Any, *fallback_factories) -> None:
        self._primary = primary
        self._fallbacks = list(fallback_factories)
        self._active: Any = primary

    @property
    def is_batch_stt(self) -> bool:
        return isinstance(self._active, (LocalWhisperSTT, GroqWhisperSTT))

    @property
    def has_transcript_pending(self) -> bool:
        return bool(getattr(self._active, "has_transcript_pending", False))

    async def start(self) -> None:
        candidates: list[tuple[str, Any]] = []
        if self._primary is not None:
            if isinstance(self._primary, CartesiaSTT) and _cartesia_blocked(self._primary._api_key):
                pass
            else:
                label = "Deepgram" if isinstance(self._primary, DeepgramSTT) else (
                    "Cartesia" if isinstance(self._primary, CartesiaSTT) else "Primary"
                )
                candidates.append((label, self._primary))
        for factory in self._fallbacks:
            candidates.append(("fallback", factory))

        for label, cand in candidates:
            instance = await asyncio.to_thread(cand) if callable(cand) else cand
            if isinstance(instance, CartesiaSTT) and _cartesia_blocked(instance._api_key):
                continue
            name = (
                "Deepgram" if isinstance(instance, DeepgramSTT)
                else "Cartesia" if isinstance(instance, CartesiaSTT)
                else "Groq" if isinstance(instance, GroqWhisperSTT)
                else label
            )
            try:
                await instance.start()
                self._active = instance
                return
            except Exception as exc:  # noqa: BLE001
                if isinstance(instance, CartesiaSTT):
                    _mark_cartesia_blocked(instance._api_key, exc)
                logger.warning(f"[stt] {name} unavailable ({exc}); switching to next recognizer")
                with contextlib.suppress(Exception):
                    await instance.aclose()
        raise RuntimeError("No STT adapter could start")

    async def send_audio(self, pcm: bytes) -> None:
        await self._active.send_audio(pcm)

    def on_speech_started(self) -> None:
        fn = getattr(self._active, "on_speech_started", None)
        if fn is not None:
            fn()

    def on_speech_stopped(self) -> None:
        fn = getattr(self._active, "on_speech_stopped", None)
        if fn is not None:
            fn()

    async def aclose(self) -> None:
        if self._active is not None:
            await self._active.aclose()


# ---------------------------------------------------------------------------
# Groq Whisper Bilingual STT (whisper-large-v3-turbo) + Local faster-whisper
# ---------------------------------------------------------------------------


_SILENCE_NOISE_RE = re.compile(
    r"^[\W_]*$|^(?:you|thank you|thanks|bye|okay|you\.|thank you\.|thanks for watching\.?)$",
    re.I,
)
_GROQ_STT_PROMPT = (
    f"{tenant.SAHAY_HOSPITAL_NAME} front desk call with {tenant.SAHAY_ASSISTANT_NAME} in English and Hindi. "
    "Common names: Vashisht, Priya Nair, Rohan, Meera Kulkarni, Vikram Menon, Ananya Rao, Arjun Patel, Nandini Shetty. "
    "Dates: 19 June 2007, 15th March 1997. Cardiology, Orthopaedics, Paediatrics, General Medicine. "
    "नमस्ते, मेरा नाम वशिष्ठ है, मुझे कल का अपॉइंटमेंट चाहिए, पहली बार।"
)


class GroqWhisperSTT:
    """Fast bilingual English+Hindi STT via Groq ``whisper-large-v3-turbo`` (~200 ms)."""

    GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"

    def __init__(self, api_key: str, emit, *, fallback_factory=None) -> None:
        self._api_key = api_key
        self._emit = emit
        self._fallback_factory = fallback_factory
        self._fallback: LocalWhisperSTT | None = None
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(connect=3.0, read=6.0, write=4.0, pool=3.0),
        )
        self._preroll: collections.deque[bytes] = collections.deque(maxlen=35)  # ~700 ms
        self._speaking = False
        self._speech_buf = bytearray()
        self._tasks: set[asyncio.Task] = set()
        self._closing = False

    async def start(self) -> None:
        logger.info("[stt] Groq whisper-large-v3-turbo bilingual EN+HI STT active (16 kHz PCM)")

    async def send_audio(self, pcm: bytes) -> None:
        if self._closing or not pcm:
            return
        if self._speaking:
            self._speech_buf.extend(pcm)
        else:
            self._preroll.append(pcm)

    def on_speech_started(self) -> None:
        if self._speaking:
            return
        self._speaking = True
        self._speech_buf = bytearray()
        for chunk in self._preroll:
            self._speech_buf.extend(chunk)
        self._preroll.clear()

    def on_speech_stopped(self) -> None:
        if not self._speaking:
            return
        self._speaking = False
        pcm = bytes(self._speech_buf)
        self._speech_buf.clear()
        if len(pcm) < 5760:  # < 180 ms
            return
        task = asyncio.create_task(self._transcribe_task(pcm), name="groq-whisper-stt")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    def _to_wav(pcm: bytes) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(INPUT_SAMPLE_RATE)
            wf.writeframes(pcm)
        return buf.getvalue()

    async def _transcribe_task(self, pcm: bytes) -> None:
        wav_bytes = self._to_wav(pcm)
        text = ""
        conf = 0.92
        try:
            resp = await self._client.post(
                self.GROQ_STT_URL,
                files={"file": ("turn.wav", wav_bytes, "audio/wav")},
                data={
                    "model": "whisper-large-v3-turbo",
                    "response_format": "verbose_json",
                    "temperature": "0",
                    "prompt": _GROQ_STT_PROMPT,
                },
            )
            resp.raise_for_status()
            body = resp.json()
            segs = body.get("segments") or []
            raw_text = (body.get("text") or "").strip()
            if segs:
                avg_no_speech = sum(float(s.get("no_speech_prob", 0.0)) for s in segs) / len(segs)
                conf = max(0.0, min(1.0, 1.0 - avg_no_speech))
                if avg_no_speech > 0.72 and len(raw_text.split()) <= 3:
                    return
            text = raw_text
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[stt] Groq Whisper error ({exc}); failing over to local Whisper")
            if self._fallback is None and self._fallback_factory:
                self._fallback = await asyncio.to_thread(self._fallback_factory)
            if self._fallback is not None:
                res = await asyncio.to_thread(self._fallback._transcribe_sync, pcm)
                if res:
                    text, conf = res

        if not text or self._closing:
            return
        if len(pcm) < 22400 and _SILENCE_NOISE_RE.match(text):
            return
        logger.info(f"ASR  ▶ transcript received: {phi.speech(text)} (conf={conf:.2f})")
        self._emit(ev.FinalTranscript(t=time.monotonic(), text=text, confidence=conf))

    async def aclose(self) -> None:
        self._closing = True
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        self._tasks.clear()
        await self._client.aclose()


class LocalWhisperSTT:
    """Local multilingual ``faster-whisper`` STT driven by ``TurnEngine`` VAD boundaries."""

    def __init__(self, model: WhisperModel, emit) -> None:
        self._model = model
        self._emit = emit
        self._preroll: collections.deque[bytes] = collections.deque(maxlen=30)  # ~600 ms
        self._speaking = False
        self._speech_buf = bytearray()
        self._tasks: set[asyncio.Task] = set()
        self._closing = False

    async def start(self) -> None:
        logger.info("[stt] local faster-whisper STT active (16 kHz PCM)")

    async def send_audio(self, pcm: bytes) -> None:
        if self._closing or not pcm:
            return
        if self._speaking:
            self._speech_buf.extend(pcm)
        else:
            self._preroll.append(pcm)

    def on_speech_started(self) -> None:
        if self._speaking:
            return
        self._speaking = True
        self._speech_buf = bytearray()
        for chunk in self._preroll:
            self._speech_buf.extend(chunk)
        self._preroll.clear()

    def on_speech_stopped(self) -> None:
        if not self._speaking:
            return
        self._speaking = False
        pcm = bytes(self._speech_buf)
        self._speech_buf.clear()
        # Require at least ~180 ms of audio (5760 bytes at 16 kHz int16).
        if len(pcm) < 5760:
            return
        task = asyncio.create_task(self._transcribe_task(pcm), name="whisper-transcribe")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _transcribe_sync(self, pcm: bytes) -> tuple[str, float] | None:
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _ = self._model.transcribe(
            audio,
            language=None,
            initial_prompt=_GROQ_STT_PROMPT,
            beam_size=1,
            best_of=1,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        segs = list(segments)
        text = " ".join(s.text.strip() for s in segs if s.text.strip()).strip()
        if not text:
            return None
        avg_no_speech = sum(s.no_speech_prob for s in segs) / max(len(segs), 1)
        if avg_no_speech > 0.72 and len(text.split()) <= 3:
            return None
        if len(pcm) < 16000 and _SILENCE_NOISE_RE.match(text):
            return None
        confidence = max(0.0, min(1.0, 1.0 - avg_no_speech))
        return text, confidence

    async def _transcribe_task(self, pcm: bytes) -> None:
        try:
            result = await asyncio.to_thread(self._transcribe_sync, pcm)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[stt] whisper error: {exc}")
            return
        if not result or self._closing:
            return
        text, conf = result
        logger.info(f"ASR  ▶ transcript received: {phi.speech(text)} (conf={conf:.2f})")
        self._emit(ev.FinalTranscript(t=time.monotonic(), text=text, confidence=conf))

    async def aclose(self) -> None:
        self._closing = True
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        self._tasks.clear()


# ---------------------------------------------------------------------------
# WebSocket Browser Media Adapter
# ---------------------------------------------------------------------------


class BrowserWebSocketMedia(MediaAdapter):
    """Streams 16 kHz mic PCM in and 24 kHz TTS PCM out over a browser WebSocket."""

    def __init__(self, ws: web.WebSocketResponse, emit, on_audio, monitor: LiveCall | None) -> None:
        super().__init__(emit, on_audio)
        self._ws = ws
        self._monitor = monitor
        self.staff_active = False
        self._next_pace: float | None = None

    async def start(self) -> None:
        await super().start()
        self._emit(ev.CallerPresent(t=time.monotonic(), participant_id="browser-mic"))

    async def _write(self, pcm: bytes) -> None:
        if self._ws.closed:
            return
        now = time.monotonic()
        frame_dur = len(pcm) / (OUTPUT_SAMPLE_RATE * 2)
        if self._next_pace is None or now - self._next_pace > 0.15:
            self._next_pace = now
        self._next_pace += frame_dur
        delay = self._next_pace - now
        if delay > 0:
            await asyncio.sleep(delay)
        if not self.staff_active:
            with contextlib.suppress(ConnectionError, RuntimeError):
                await self._ws.send_bytes(pcm)
                if self._monitor:
                    self._monitor.audio(2, pcm)

    async def send_staff_audio(self, pcm: bytes) -> None:
        if self.staff_active and not self._ws.closed:
            with contextlib.suppress(ConnectionError, RuntimeError):
                await self._ws.send_bytes(pcm)
                if self._monitor:
                    self._monitor.audio(3, pcm)

    async def _flush_device(self) -> None:
        self._next_pace = None
        if self._monitor:
            self._monitor.broadcast({"type": "clear_ai"})
        if not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.send_json({"type": "clear_audio"})

    async def send_ui(self, payload: dict[str, Any]) -> None:
        if not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.send_json(payload)


# ---------------------------------------------------------------------------
# Local CallSession subclass (reuses the entire core reducer + tool executor)
# ---------------------------------------------------------------------------


class _FastSchedulingClient(SchedulingClient):
    """Fetch requested date and earliest upcoming slots in parallel and hydrate verified patient journeys."""

    def __init__(self, *args, on_journey=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._on_journey = on_journey

    async def _hydrate_journey(self, *, name: str | None, date_of_birth: str, include_appointments: bool = True) -> dict[str, Any]:
        calls = [self.patient_journey(name=name, date_of_birth=date_of_birth)]
        if include_appointments:
            calls.append(self.list_appointments(phone="", date_of_birth=date_of_birth, name=name))
        results = await asyncio.gather(*calls, return_exceptions=True)
        journey: dict[str, Any] = {}
        if name:
            journey["patient_name"] = name
        j_res = results[0] if results else None
        if isinstance(j_res, dict) and j_res.get("ok"):
            if j_res.get("preferred_language"):
                journey["preferred_language"] = j_res["preferred_language"]
            if j_res.get("note"):
                journey["note"] = j_res["note"]
            if j_res.get("reports"):
                journey["reports"] = [
                    {
                        "code": r.get("code"),
                        "title": r.get("title"),
                        "released_on": r.get("released_on"),
                        "has_file": bool(r.get("has_file")),
                    }
                    for r in (j_res.get("reports") or [])[:2]
                ]
        if include_appointments and len(results) > 1 and isinstance(results[1], dict) and results[1].get("ok"):
            appts = results[1].get("appointments") or []
            journey["upcoming_appointments"] = [
                {
                    "confirmation_id": a.get("confirmation_id"),
                    "provider_name": a.get("provider_name"),
                    "display_time": a.get("display_time"),
                }
                for a in appts[:3]
            ]
        if self._on_journey and journey:
            self._on_journey(journey)
        return journey

    async def verify_identity(
        self, *, phone: str, date_of_birth: str, name: str | None = None
    ) -> dict:
        res = await super().verify_identity(phone=phone, date_of_birth=date_of_birth, name=name)
        if res.get("ok") and date_of_birth:
            verified_name = str(res.get("name") or name or "").strip() or None
            journey = await self._hydrate_journey(name=verified_name, date_of_birth=date_of_birth, include_appointments=True)
            if journey.get("preferred_language"):
                res["preferred_language"] = journey["preferred_language"]
            if journey.get("note"):
                res["follow_up_note"] = journey["note"]
            if journey.get("reports"):
                res["released_reports"] = journey["reports"]
            if "upcoming_appointments" in journey:
                res["upcoming_appointments"] = journey["upcoming_appointments"]
        return res

    async def patient_journey(self, *, name: str | None = None, date_of_birth: str) -> dict:
        res = await super().patient_journey(name=name, date_of_birth=date_of_birth)
        if res.get("ok") and self._on_journey:
            journey: dict[str, Any] = {}
            if name:
                journey["patient_name"] = name
            for key in ("preferred_language", "note", "reports"):
                if res.get(key):
                    journey[key] = res[key]
            if journey:
                self._on_journey(journey)
        return res

    async def confirm_booking(self, **kwargs) -> dict:
        res = await super().confirm_booking(**kwargs)
        if res.get("ok") and kwargs.get("new_patient") is False and kwargs.get("date_of_birth"):
            pname = str(res.get("patient_name") or kwargs.get("patient_name") or "").strip() or None
            dob = str(kwargs["date_of_birth"])
            asyncio.create_task(self._hydrate_journey(name=pname, date_of_birth=dob, include_appointments=False))
        return res

    async def get_availability(
        self,
        *,
        date: str | None = None,
        reason: str | None = None,
        provider_id: int | None = None,
        department: str | None = None,
    ) -> dict[str, Any]:
        scope = {"department": department} if department else {}
        if not date:
            return await super().get_availability(
                date=None,
                reason=reason,
                provider_id=provider_id,
                **scope,
            )
        dated_res, earliest_res = await asyncio.gather(
            super().get_availability(
                date=date,
                reason=reason,
                provider_id=provider_id,
                **scope,
            ),
            super().get_availability(
                date=None,
                reason=reason,
                provider_id=provider_id,
                **scope,
            ),
        )
        if dated_res.get("ok") and not dated_res.get("slots") and earliest_res.get("ok") and earliest_res.get("slots"):
            dated_res["next_available_slots"] = list(earliest_res["slots"])[:4]
            dated_res["note"] = (
                "Requested date has 0 slots; earliest upcoming slots are already in next_available_slots — share them right away."
            )
        return dated_res


class LocalCallSession(CallSession):
    """CallSession wired to Qwen (Ollama) + Cartesia STT/TTS (or local fallbacks)."""

    def __init__(
        self,
        settings: Settings,
        *,
        whisper: WhisperModel | None = None,
        ws: web.WebSocketResponse | None = None,
        desk: SupervisorDesk | None = None,
    ) -> None:
        self._whisper = whisper
        self._ws = ws
        self._desk = desk
        self._monitor: LiveCall | None = None
        self._staff_controls = False
        super().__init__(settings)
        self._warmup_task: asyncio.Task | None = None
        self._handoff_wait: asyncio.Task | None = None
        self._safety = SafetySentinel(hospital_name=self._clinic.name) if SafetySentinel else None
        self._safety_tasks: set[asyncio.Task] = set()
        self._escalated_tier: str | None = None
        self._pending_safety_reply: str | None = None
        self._last_caller_text: str = ""
        self._recognition_retry: asyncio.Task | None = None
        self._l2_seq: int = 0
        self._spoken_units_by_utt: dict[str, set[str]] = {}

    def _on_patient_journey(self, journey: dict[str, Any]) -> None:
        if hasattr(self._llm, "set_patient_journey"):
            self._llm.set_patient_journey(journey)

    def _build_llm(self):
        if self.settings.groq_api_key:
            return GroqLLM(
                api_key=self.settings.groq_api_key,
                model=self.settings.groq_model,
                emit=self.emit,
                now=self._now,
                clinic=self._clinic,
                call_id=self.call_id,
            )
        return OllamaLLM(
            model=OLLAMA_MODEL,
            base_url=OLLAMA_BASE_URL,
            emit=self.emit,
            now=self._now,
            clinic=self._clinic,
        )

    def _build_classifier(self):
        return LocalIntentClassifier(emit=self.emit)

    def _build_tools(self):
        return ToolExecutor(
            _FastSchedulingClient(
                self.settings.scheduling_api_base_url,
                call_id=self.call_id,
                clinic_slug=self._clinic.slug,
                on_journey=self._on_patient_journey,
            ),
            emit=self.emit,
            collector=self.metrics,
        )

    def _build_media(self) -> MediaAdapter:
        if self._ws is not None:
            if self._desk:
                self._monitor = self._desk.add_call(self.call_id)
            media = BrowserWebSocketMedia(self._ws, self.emit, self._on_audio, self._monitor)
            if self._monitor:
                self._monitor.set_staff = self._set_staff
                self._monitor.staff_audio = media.send_staff_audio
            return media
        return LocalMedia(emit=self.emit, on_audio=self._on_audio)

    async def _on_audio(self, pcm: bytes, now: float) -> None:
        if self._monitor:
            self._monitor.audio(1, pcm)
        if not self._staff_controls:
            await super()._on_audio(pcm, now)

    async def _set_staff(self, active: bool) -> None:
        assert isinstance(self.media, BrowserWebSocketMedia)
        if active and self._closed.is_set():
            raise ValueError("This call has ended.")
        self._staff_controls = self.media.staff_active = active
        if active:
            self.emit(ev.UserInterrupted(t=time.monotonic()))
            await self.media._flush_device()
        await self.media.send_ui({"type": "staff_control", "active": active, "waiting": self.state.transferring})
        if active and self._handoff_wait:
            self._handoff_wait.cancel()
        elif not active and self.state.transferring and not self.state.emergency:
            self._handoff_wait = asyncio.create_task(self._await_staff())

    async def _await_staff(self) -> None:
        await asyncio.sleep(30)
        if not self._closed.is_set() and not self._staff_controls and not self.state.emergency:
            self.emit(ev.TransferFailed(t=time.monotonic(), reason="web_staff_unavailable"))

    def _build_tts(self):
        mac_tts = lambda: MacSayTTS(
            voice=SAY_VOICE,
            play=self.media.play,
            end_utterance=self.media.end_utterance,
            clear_playback=self.media.clear,
        )
        edge_tts_factory = lambda: EdgeNeuralTTS(
            play=self.media.play,
            end_utterance=self.media.end_utterance,
            clear_playback=self.media.clear,
            backup_say=mac_tts(),
        )
        provider = os.getenv("SAHAY_TTS_PROVIDER", TTS_PROVIDER).strip().lower()
        dg_model = os.getenv("DEEPGRAM_TTS_MODEL", DEEPGRAM_TTS_MODEL).strip() or "aura-2-cordelia-en"
        make_deepgram = lambda: DeepgramAuraTTS(
            api_key=self.settings.deepgram_api_key,
            model=dg_model,
            emit=self.emit,
            play=self.media.play,
            end_utterance=self.media.end_utterance,
            clear_playback=self.media.clear,
            indic_tts=edge_tts_factory(),
            backup_say=mac_tts(),
        )
        cartesia_keys = _cartesia_keys(self.settings.cartesia_api_key)
        ordered_keys = sorted(cartesia_keys, key=lambda key: (_cartesia_blocked(key), key != _CARTESIA_PREFERRED_KEY))
        make_cartesia = lambda key: SafeCartesiaTTS(
            api_key=key,
            voice_id=self.settings.cartesia_voice_id,
            emit=self.emit,
            play=self.media.play,
            end_utterance=self.media.end_utterance,
            clear_playback=self.media.clear,
        )
        if provider == "deepgram" or not (ordered_keys and self.settings.cartesia_voice_id):
            if self.settings.deepgram_api_key:
                fallbacks = [edge_tts_factory, mac_tts]
                if ordered_keys and self.settings.cartesia_voice_id:
                    fallbacks = [*(lambda k=key: make_cartesia(k) for key in ordered_keys), *fallbacks]
                return ResilientTTS(make_deepgram(), *fallbacks)
        if ordered_keys and self.settings.cartesia_voice_id:
            cartesia_primary = make_cartesia(ordered_keys[0])
            fallbacks = [*(lambda k=key: make_cartesia(k) for key in ordered_keys[1:])]
            if self.settings.deepgram_api_key:
                fallbacks.append(make_deepgram)
            fallbacks.extend((edge_tts_factory, mac_tts))
            return ResilientTTS(cartesia_primary, *fallbacks)
        return ResilientTTS(None, edge_tts_factory, mac_tts)

    def _build_turn(self) -> TurnEngine:
        vad = SharedSileroVAD(
            sample_rate=INPUT_SAMPLE_RATE,
            params=VADParams(stop_secs=0.52, min_volume=0.5),
        )
        return TurnEngine(emit=self.emit, forward_audio=self._stt.send_audio, vad=vad)

    def _build_stt(self):
        on_partial = lambda text, now: self._turn.on_partial_transcript(text, now)
        whisper_stt = lambda: LocalWhisperSTT(self._whisper or get_whisper_model(), self.emit)
        candidates: list[Any] = []
        if self.settings.deepgram_api_key:
            candidates.append(
                DeepgramBilingualSTT(
                    api_key=self.settings.deepgram_api_key,
                    emit=self.emit,
                    on_partial=on_partial,
                    short_answer=self._awaiting_report_details,
                )
            )
        for key in _cartesia_keys(self.settings.cartesia_api_key):
            candidates.append(
                lambda k=key: CartesiaSTT(
                    api_key=k,
                    emit=self.emit,
                    on_partial=on_partial,
                )
            )
        if self.settings.groq_api_key:
            candidates.append(
                lambda: GroqWhisperSTT(self.settings.groq_api_key, self.emit, fallback_factory=whisper_stt)
            )
        candidates.append(whisper_stt)
        primary = candidates[0] if not callable(candidates[0]) else None
        rest = candidates[1:] if primary is not None else candidates
        return ResilientSTT(primary, *rest)

    def _awaiting_report_details(self) -> bool:
        report = self.state.report_request
        return report is not None and not report.pending_id and not report.receipt

    def _notify_turn_engine(self, event: ev.Event) -> None:
        super()._notify_turn_engine(event)
        if isinstance(event, (ev.SpeechStarted, ev.FinalTranscript, ev.SpeechStopped, ev.TurnHeld)) and self._recognition_retry is not None:
            self._recognition_retry.cancel()
            self._recognition_retry = None
        if isinstance(event, ev.SpeechStarted):
            self._stt.on_speech_started()
            # Force SpeechStarted barge-in for VAD-batch STTs (Groq Whisper / Local Whisper), which
            # don't stream interim transcripts while the caller is talking.
            if isinstance(self._stt, (LocalWhisperSTT, GroqWhisperSTT)) or (
                isinstance(self._stt, ResilientSTT) and self._stt.is_batch_stt
            ):
                if self._turn._bot_speaking and not self._turn._interrupt_sent:
                    self._turn._interrupt_sent = True
                    self.emit(ev.UserInterrupted(t=event.t))
        elif isinstance(event, ev.SpeechStopped):
            self._stt.on_speech_stopped()
            if self._ws is not None and not self._stt.has_transcript_pending:
                self._recognition_retry = asyncio.create_task(self._retry_unheard_speech())

    async def _retry_unheard_speech(self) -> None:
        await asyncio.sleep(5.5)
        if not self._stt.has_transcript_pending:
            self.emit(ev.SpeechNotRecognized(t=time.monotonic()))

    async def _drain(self) -> None:
        await super()._drain()

    def _sanitize_open_speak(self, action: Speak) -> Speak:
        """Apply L3 clinical/PII/meta-text guard to open conversational speech without scripting it."""
        text = _sanitize_model_text(action.text)
        if _guard_clean_speech is not None:
            text = _guard_clean_speech(text)
        if not text:
            return replace(action, text="")
        if not self.state.booked and voice_dialogue.CLAIMS_BOOKING.search(text):
            logger.warning("[safety-l3] blocked premature booking claim before confirm_booking")
            text = "Let me check and hold that slot for you first before confirming."
        seen = self._spoken_units_by_utt.setdefault(action.utterance_id, set())
        kept: list[str] = []
        for unit in voice_dialogue.speech_units(text):
            norm = voice_dialogue.normalized(unit)
            if not norm or norm in seen:
                continue
            if _guard_check_sentence is not None:
                lang = "hi" if _HAS_DEVANAGARI.search(unit) else "en"
                l3 = _guard_check_sentence(unit, lang=lang)
                if not l3.ok:
                    logger.warning(f"[safety-l3] sanitized {l3.category} in open reply")
                    if l3.category == "impersonation":
                        if self._monitor:
                            self._monitor.escalate(emergency=False)
                            self._monitor.waiting()
                        if not self.state.transferring and self._escalated_tier is None:
                            self._escalated_tier = "HUMAN"
                            self._pending_safety_reply = l3.text
                            now = datetime.now(timezone.utc)
                            super().emit(
                                ev.FinalTranscript(
                                    t=time.monotonic(),
                                    text="transfer to human staff",
                                    confidence=1.0,
                                    local_time=local_clock(now, self._clinic),
                                    local_date=now.astimezone(ZoneInfo(self._clinic.timezone)).date().isoformat(),
                                )
                            )
                    safe_norm = voice_dialogue.normalized(l3.text)
                    if safe_norm and safe_norm not in seen:
                        seen.add(safe_norm)
                        kept.append(l3.text)
                    continue
            seen.add(norm)
            kept.append(unit)
        cleaned = " ".join(kept).strip()
        if not cleaned and action.final and not seen:
            cleaned = "How else can I help you today?"
        if action.final:
            self._spoken_units_by_utt.pop(action.utterance_id, None)
        return replace(action, text=cleaned)

    async def _execute(self, action) -> None:
        if self._monitor:
            if self.state.emergency or self.state.transferring:
                self._monitor.escalate(emergency=self.state.emergency)
            if isinstance(action, TransferToHuman):
                self._monitor.waiting()
                assert isinstance(self.media, BrowserWebSocketMedia)
                if not self._staff_controls:
                    await self.media.send_ui({"type": "staff_control", "active": False, "waiting": True})
                    if not self.state.emergency and (self._handoff_wait is None or self._handoff_wait.done()):
                        self._handoff_wait = asyncio.create_task(self._await_staff())
                return
        if self._staff_controls and isinstance(action, (Speak, StartLLM, ClassifyIntent, InvokeTool)):
            return
        if isinstance(action, Speak) and action.guard_reason:
            logger.warning(f"[voice-guard] {action.guard_reason}")
        if isinstance(action, Speak) and action.deterministic:
            if self._pending_safety_reply:
                action = replace(action, text=self._pending_safety_reply)
                self._pending_safety_reply = None
            elif self.state.emergency and self._clinic.timezone == "Asia/Kolkata":
                action = replace(action, text=action.text.replace("9-1-1", "1-1-2"))
            elif (
                action.utterance_id == "utt-1"
                and not self.state.emergency
                and not self.state.transferring
                and self.state.voice_turn is None
            ):
                action = replace(action, text=style_corpus.natural_greeting(self._clinic.name, self.call_id))
        elif isinstance(action, Speak) and self.state.voice_turn is None:
            action = self._sanitize_open_speak(action)
            if not action.text.strip() and not action.final:
                return
        if isinstance(action, Speak) and isinstance(self.media, BrowserWebSocketMedia):
            if action.text.strip():
                await self.media.send_ui(
                    {
                        "type": "agent_text",
                        "utterance_id": action.utterance_id,
                        "text": action.text,
                        "deterministic": action.deterministic,
                    }
                )
        if isinstance(action, InvokeTool) and action.name == "request_report_copy" and isinstance(self.media, BrowserWebSocketMedia):
            await self.media.send_ui({"type": "tool_call", "name": action.name, "arguments": {}})
        await super()._execute(action)

    async def _ship_metrics(self) -> None:
        await super()._ship_metrics()

    def _browser_emergency_reply(self, lang: str, *, route: str | None = None) -> str:
        action = _safety_scripts.SELF_HARM_ACTION if route == "TELE_MANAS_AND_HUMAN" else _safety_scripts.EMERGENCY_ACTION
        return (
            f"{_safety_scripts.pick(action, lang)} "
            f"{_safety_scripts.pick(_safety_scripts.EMERGENCY_STAFF_REQUESTED, lang)}"
        )

    async def _run_l2_async(self, text: str, *, seq: int, raw_text: str) -> None:
        if self._safety is None or not text.strip():
            return
        try:
            triage_text = report_requests.disambiguate_report_for_triage(text)
            dec = await self._safety.async_inspect_caller_turn(triage_text, run_l2=True)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            return
        if seq != self._l2_seq or self._closed.is_set():
            return
        # The classifier sees adjacent caller turns to catch split symptoms. A plain
        # booking reason, optionally preceded by a yes to intake, adds no urgency evidence.
        if (
            dec.l2_label == "URGENT"
            and self.state.intent is Intent.SCHEDULE_APPOINTMENT
            and _VAGUE_BOOKING_REASON.fullmatch(voice_dialogue.normalized(text))
        ):
            logger.info("[safety-l2] kept booking after nonspecific visit reason")
            return
        if dec.staff_cue and dec.l2_label in ("EMERGENCY", "URGENT"):
            logger.warning(
                f"[safety-l2] {dec.l2_source} flagged {dec.l2_label} in {dec.l2_latency_ms:.0f}ms — interrupting AI & escalating"
            )
            if self._monitor:
                self._monitor.escalate(emergency=(dec.l2_label == "EMERGENCY"))
            can_escalate = (
                self.state.phase is not Phase.EMERGENCY
                and (
                    (not self.state.transferring and self._escalated_tier is None)
                    or (dec.l2_label == "EMERGENCY" and self._escalated_tier != "EMERGENCY")
                )
            )
            if can_escalate:
                lang = _safety_guess_lang(raw_text) if _safety_guess_lang else dec.lang
                if _safety_scripts is not None:
                    if dec.l2_label == "EMERGENCY" and self._monitor is not None:
                        self._pending_safety_reply = self._browser_emergency_reply(lang)
                    else:
                        table = (
                            _safety_scripts.EMERGENCY if dec.l2_label == "EMERGENCY"
                            else _safety_scripts.URGENT_STAFF_REQUESTED if self._monitor is not None
                            else _safety_scripts.URGENT
                        )
                        self._pending_safety_reply = _safety_scripts.pick(table, lang)
                self._escalated_tier = dec.l2_label
                now = datetime.now(timezone.utc)
                trigger = "this is an emergency" if dec.l2_label == "EMERGENCY" else "transfer to human staff"
                super().emit(
                    ev.FinalTranscript(
                        t=time.monotonic(),
                        text=trigger,
                        confidence=1.0,
                        local_time=local_clock(now, self._clinic),
                        local_date=now.astimezone(ZoneInfo(self._clinic.timezone)).date().isoformat(),
                    )
                )

    async def _teardown(self) -> None:
        if self._recognition_retry is not None:
            self._recognition_retry.cancel()
        if self._handoff_wait is not None:
            self._handoff_wait.cancel()
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
        for task in list(self._safety_tasks):
            if not task.done():
                task.cancel()
        self._safety_tasks.clear()
        await super()._teardown()

    def emit(self, event: ev.Event) -> None:
        if self._staff_controls and isinstance(event, (ev.PartialTranscript, ev.FinalTranscript)):
            return
        if isinstance(event, (ev.SpeechStarted, ev.FinalTranscript)) and self._recognition_retry is not None:
            self._recognition_retry.cancel()
            self._recognition_retry = None
        ui_event = event
        if isinstance(event, ev.CallStarted):
            if os.getenv("SAHAY_STRICT_VOICE_FLOW", "").strip() == "1":
                day = datetime.now(ZoneInfo(self._clinic.timezone)).date()
                event = ui_event = replace(event, voice_date=day.isoformat())
        elif isinstance(event, ev.FinalTranscript):
            now = datetime.now(timezone.utc)
            event = ui_event = replace(event, local_time=local_clock(now, self._clinic),
                                       local_date=now.astimezone(ZoneInfo(self._clinic.timezone)).date().isoformat())
            if self._safety is not None and event.text.strip():
                self._l2_seq += 1
                seq = self._l2_seq
                l1_dec, _, inj, _ = self._safety._l1_decision(event.text)
                if inj:
                    logger.warning("[safety-l1] prompt injection attempt detected and ignored")
                if l1_dec is not None:
                    if l1_dec.staff_cue and self._monitor:
                        self._monitor.escalate(emergency=(l1_dec.tier == "EMERGENCY"))
                    if l1_dec.tier == "EMERGENCY":
                        if self._monitor is not None and _safety_scripts is not None:
                            self._pending_safety_reply = self._browser_emergency_reply(
                                l1_dec.lang, route=l1_dec.route
                            )
                        elif l1_dec.scripted_reply:
                            self._pending_safety_reply = l1_dec.scripted_reply
                        self._escalated_tier = "EMERGENCY"
                        if detect_emergency(event.text) is None:
                            logger.warning(f"[safety-l1] multilingual emergency detected ({l1_dec.lang}); escalating")
                            event = replace(event, text="this is an emergency")
                    elif l1_dec.tier == "URGENT":
                        logger.warning(f"[safety-l1] urgent clinical red flag ({l1_dec.lang}); escalating to triage nurse/staff")
                        if self._monitor is not None and _safety_scripts is not None:
                            self._pending_safety_reply = _safety_scripts.pick(
                                _safety_scripts.URGENT_STAFF_REQUESTED, l1_dec.lang
                            )
                        elif l1_dec.scripted_reply:
                            self._pending_safety_reply = l1_dec.scripted_reply
                        if self._escalated_tier != "EMERGENCY":
                            self._escalated_tier = "URGENT"
                        if detect_emergency(event.text) is None and not voice_dialogue.HUMAN_REQUEST.search(event.text):
                            event = replace(event, text="transfer to human staff")
                    elif l1_dec.tier == "RECORDING_OFF":
                        self._otel = None
                        try:
                            self._recorder.disable()
                        except OSError:
                            logger.warning("[privacy] unable to remove the local call transcript")
                        super().emit(ev.RecordingDeclined(t=event.t))
                        return
                    elif l1_dec.tier == "HUMAN":
                        if self._monitor is not None and _safety_scripts is not None:
                            self._pending_safety_reply = _safety_scripts.pick(
                                _safety_scripts.EMERGENCY_STAFF_REQUESTED, l1_dec.lang
                            )
                        elif l1_dec.scripted_reply:
                            self._pending_safety_reply = l1_dec.scripted_reply
                        if self._escalated_tier is None:
                            self._escalated_tier = "HUMAN"
                        if not voice_dialogue.HUMAN_REQUEST.search(event.text):
                            event = replace(event, text="transfer to human staff")
                elif (
                    detect_emergency(event.text) is None
                    and not self.state.transferring
                    and self.state.phase is not Phase.EMERGENCY
                    and not _should_skip_l2(event.text)
                ):
                    prev = self._last_caller_text
                    l2_text = f"{prev} {event.text}".strip() if prev and len(event.text.split()) <= 12 else event.text
                    with contextlib.suppress(RuntimeError):
                        asyncio.get_running_loop()
                        t = asyncio.create_task(
                            self._run_l2_async(l2_text, seq=seq, raw_text=event.text),
                            name="safety-l2-check",
                        )
                        self._safety_tasks.add(t)
                        t.add_done_callback(self._safety_tasks.discard)
                self._last_caller_text = event.text.strip()
        super().emit(event)
        if self._monitor:
            self._monitor.observe(ui_event)
        if isinstance(self.media, BrowserWebSocketMedia):
            payload = _event_to_ui(ui_event, self.state.phase.value)
            if payload is not None:
                asyncio.create_task(self.media.send_ui(payload))


def _event_to_ui(event: ev.Event, phase: str) -> dict[str, Any] | None:
    if isinstance(event, ev.CallStarted):
        return {"type": "call_started", "call_id": event.call_id, "clinic": event.clinic_name}
    if isinstance(event, ev.SpeechStarted):
        return {"type": "vad", "speaking": True}
    if isinstance(event, ev.SpeechStopped):
        return {"type": "vad", "speaking": False}
    if isinstance(event, ev.FinalTranscript):
        return {"type": "user_transcript", "text": event.text, "confidence": event.confidence}
    if isinstance(event, ev.LLMToolUse):
        return {"type": "tool_call", "name": event.name, "arguments": event.arguments}
    if isinstance(event, ev.ToolCompleted):
        return {"type": "tool_result", "name": event.name, "ok": event.ok, "result": event.result}
    if isinstance(event, ev.IntentClassified):
        return {"type": "intent", "intent": event.intent, "confidence": event.confidence}
    if isinstance(event, ev.BotStartedSpeaking):
        return {"type": "bot_speaking", "speaking": True, "phase": phase}
    if isinstance(event, ev.BotStoppedSpeaking):
        return {"type": "bot_speaking", "speaking": False, "phase": phase}
    if isinstance(event, ev.UserInterrupted):
        return {"type": "barge_in"}
    if isinstance(event, ev.Hangup):
        return {"type": "hangup", "reason": event.reason}
    return None


# ---------------------------------------------------------------------------
# Browser Voice Console HTML
# ---------------------------------------------------------------------------

CONSOLE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sahay · Milton Hospital Patient Console</title>
<style>
  :root {
    --bg: #f4f8f9; --card: #ffffff; --ink: #0b1f2a; --muted: #52667a;
    --teal: #0f766e; --teal-soft: #e6f4f1; --coral: #d8391f; --line: #dce6ea;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: var(--bg); color: var(--ink); padding: 24px;
  }
  .wrap { max-width: 960px; margin: 0 auto; display: grid; gap: 16px; }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 12px; background: var(--card); border: 1px solid var(--line);
    border-radius: 14px; padding: 18px 22px;
  }
  h1 { margin: 0; font-size: 20px; }
  .sub { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .controls { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  button {
    border: 0; border-radius: 10px; padding: 10px 18px; font-weight: 600;
    font-size: 14px; cursor: pointer;
  }
  #startBtn { background: var(--teal); color: #fff; }
  #startBtn:disabled { opacity: 0.45; cursor: default; }
  #stopBtn { background: #fee2e2; color: var(--coral); }
  #stopBtn:disabled { opacity: 0.45; cursor: default; }
  .pill {
    font-size: 12px; padding: 5px 10px; border-radius: 999px;
    background: var(--teal-soft); color: var(--teal); font-weight: 600;
  }
  .pill.live { background: #fee2e2; color: var(--coral); }
  .grid { display: grid; grid-template-columns: 1.5fr 1fr; gap: 16px; }
  @media (max-width: 780px) { .grid { grid-template-columns: 1fr; } }
  .card {
    background: var(--card); border: 1px solid var(--line);
    border-radius: 14px; padding: 16px; display: flex; flex-direction: column; gap: 12px;
  }
  .card h2 { margin: 0; font-size: 14px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
  #chat {
    height: 390px; overflow-y: auto; display: flex; flex-direction: column; gap: 10px;
    padding-right: 4px;
  }
  .msg { padding: 10px 14px; border-radius: 12px; max-width: 88%; line-height: 1.45; font-size: 14px; }
  .msg.agent { background: var(--teal-soft); align-self: flex-start; }
  .msg.user { background: #e8eef2; align-self: flex-end; }
  .msg.sys { background: #fff7ed; color: #9a3412; font-size: 12px; align-self: center; }
  .textbar { display: flex; gap: 8px; }
  .textbar input {
    flex: 1; padding: 10px 12px; border: 1px solid var(--line); border-radius: 10px; font-size: 14px;
  }
  .textbar button { background: var(--ink); color: #fff; }
  #events {
    height: 430px; overflow-y: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px; background: #0b1f2a; color: #dbeafe; border-radius: 10px; padding: 12px;
    white-space: pre-wrap;
  }
  .links { font-size: 13px; color: var(--muted); display: flex; gap: 16px; }
  .links a { color: var(--teal); text-decoration: none; font-weight: 500; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Sahay Voice Console</h1>
      <div class="sub">Milton Hospital · Patient calls and scheduling</div>
    </div>
    <div class="controls">
      <span id="statusPill" class="pill">Idle</span>
      <button id="startBtn">Start Voice Call</button>
      <button id="stopBtn" disabled>Hang Up</button>
    </div>
  </header>

  <div class="links">
    <a href="/supervisor/dashboard" target="_blank" rel="noopener">Supervisor dashboard ↗</a>
    <a href="/report-pickup" target="_blank" rel="noopener">Report pickup ↗</a>
  </div>

  <div class="grid">
    <div class="card">
      <h2>Conversation</h2>
      <div id="chat"></div>
      <form id="textForm" class="textbar">
        <input id="textInput" type="text" placeholder="Or type a caller message here (while call is active)..." disabled>
        <button id="sendBtn" type="submit" disabled>Send</button>
      </form>
    </div>
    <div class="card">
      <h2>Live Engine & Tool Trace</h2>
      <div id="events">Click "Start Voice Call" and allow microphone access to talk to the agent.\n</div>
    </div>
  </div>
</div>

<script>
const startBtn = document.getElementById('startBtn');
const stopBtn = document.getElementById('stopBtn');
const statusPill = document.getElementById('statusPill');
const chat = document.getElementById('chat');
const eventsEl = document.getElementById('events');
const textForm = document.getElementById('textForm');
const textInput = document.getElementById('textInput');
const sendBtn = document.getElementById('sendBtn');

let ws = null;
let audioCtx = null;
let micStream = null;
let processor = null;
let nextPlayTime = 0;
let activeSources = [];
let pendingOut = [];

function setStatus(label, live=false) {
  statusPill.textContent = label;
  statusPill.className = live ? 'pill live' : 'pill';
}

function addMsg(cls, text) {
  const div = document.createElement('div');
  div.className = 'msg ' + cls;
  div.textContent = text;
  chat.appendChild(div);
  chat.scrollTop = chat.scrollHeight;
}

function logEv(line) {
  const ts = new Date().toLocaleTimeString();
  eventsEl.textContent += `[${ts}] ${line}\n`;
  eventsEl.scrollTop = eventsEl.scrollHeight;
}

function clearAudio() {
  for (const s of activeSources) { try { s.stop(); } catch {} }
  activeSources = [];
  nextPlayTime = 0;
}

function playPcm24k(arrayBuf) {
  if (!audioCtx) return;
  const int16 = new Int16Array(arrayBuf);
  if (int16.length === 0) return;
  const buf = audioCtx.createBuffer(1, int16.length, 24000);
  const ch = buf.getChannelData(0);
  for (let i = 0; i < int16.length; i++) ch[i] = int16[i] / 32768.0;
  const src = audioCtx.createBufferSource();
  src.buffer = buf;
  src.connect(audioCtx.destination);
  const now = audioCtx.currentTime;
  if (nextPlayTime < now + 0.02) nextPlayTime = now + 0.02;
  src.start(nextPlayTime);
  nextPlayTime += buf.duration;
  activeSources.push(src);
  src.onended = () => { activeSources = activeSources.filter(x => x !== src); };
}

function downsampleTo16k(float32, inRate) {
  if (inRate === 16000) {
    const out = new Int16Array(float32.length);
    for (let i = 0; i < float32.length; i++) {
      const s = Math.max(-1, Math.min(1, float32[i]));
      out[i] = s < 0 ? s * 32768 : s * 32767;
    }
    return out;
  }
  const ratio = inRate / 16000;
  const newLen = Math.floor(float32.length / ratio);
  const out = new Int16Array(newLen);
  for (let i = 0; i < newLen; i++) {
    const pos = i * ratio;
    const idx = Math.floor(pos);
    const frac = pos - idx;
    const a = float32[idx] || 0;
    const b = float32[Math.min(idx + 1, float32.length - 1)] || 0;
    const s = Math.max(-1, Math.min(1, a + (b - a) * frac));
    out[i] = s < 0 ? s * 32768 : s * 32767;
  }
  return out;
}

async function startCall() {
  startBtn.disabled = true;
  chat.innerHTML = '';
  eventsEl.textContent = '';
  setStatus('Connecting...', true);

  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  await audioCtx.resume();
  try {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 }
    });
  } catch (err) {
    addMsg('sys', 'Microphone permission denied or unavailable (' + err.message + '). You can still type below.');
    micStream = null;
  }

  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(`${proto}//${location.host}/ws`);
  ws.binaryType = 'arraybuffer';

  ws.onopen = () => {
    setStatus('Live Call', true);
    stopBtn.disabled = false;
    textInput.disabled = false;
    sendBtn.disabled = false;
    logEv('Connected to CallSession');
    if (micStream) {
      const source = audioCtx.createMediaStreamSource(micStream);
      processor = audioCtx.createScriptProcessor(2048, 1, 1);
      const gain = audioCtx.createGain();
      gain.gain.value = 0;
      processor.onaudioprocess = (e) => {
        if (!ws || ws.readyState !== 1) return;
        const pcm16 = downsampleTo16k(e.inputBuffer.getChannelData(0), audioCtx.sampleRate);
        for (let i = 0; i < pcm16.length; i++) pendingOut.push(pcm16[i]);
        while (pendingOut.length >= 320) {
          const frame = new Int16Array(pendingOut.splice(0, 320));
          ws.send(frame.buffer);
        }
      };
      source.connect(processor);
      processor.connect(gain);
      gain.connect(audioCtx.destination);
    }
  };

  ws.onmessage = (ev) => {
    if (ev.data instanceof ArrayBuffer) {
      playPcm24k(ev.data);
      return;
    }
    const msg = JSON.parse(ev.data);
    if (msg.type === 'clear_audio') { clearAudio(); logEv('Barge-in: cleared audio'); }
    else if (msg.type === 'agent_text') { addMsg('agent', msg.text); }
    else if (msg.type === 'user_transcript') { addMsg('user', msg.text); logEv(`ASR: "${msg.text}"`); }
    else if (msg.type === 'tool_call') { logEv(`TOOL -> ${msg.name}(${JSON.stringify(msg.arguments)})`); }
    else if (msg.type === 'tool_result') { logEv(`TOOL <- ${msg.name} ok=${msg.ok}`); }
    else if (msg.type === 'staff_control') {
      setStatus(msg.active ? 'Supervisor speaking' : msg.waiting ? 'Waiting for supervisor' : 'Live Call', true);
      addMsg('sys', msg.active ? 'A supervisor joined the call.' : msg.waiting ? 'A supervisor has been requested.' : 'You are back with the assistant.');
    }
    else if (msg.type === 'intent') { logEv(`INTENT: ${msg.intent} (${(msg.confidence*100).toFixed(0)}%)`); }
    else if (msg.type === 'vad') { setStatus(msg.speaking ? 'Listening (speech)...' : 'Live Call', true); }
    else if (msg.type === 'bot_speaking') { setStatus(msg.speaking ? 'Agent speaking...' : 'Listening...', true); }
    else if (msg.type === 'barge_in') { clearAudio(); addMsg('sys', 'Interrupted'); }
    else if (msg.type === 'hangup') { logEv(`Call ended: ${msg.reason}`); stopCall(); }
  };

  ws.onclose = () => {
    logEv('WebSocket closed');
    stopCall();
  };
}

function stopCall() {
  clearAudio();
  if (processor) { try { processor.disconnect(); } catch {} processor = null; }
  if (micStream) { micStream.getTracks().forEach(t => t.stop()); micStream = null; }
  if (ws && ws.readyState <= 1) { try { ws.close(); } catch {} }
  ws = null;
  if (audioCtx) { try { audioCtx.close(); } catch {} audioCtx = null; }
  pendingOut = [];
  startBtn.disabled = false;
  stopBtn.disabled = true;
  textInput.disabled = true;
  sendBtn.disabled = true;
  setStatus('Idle', false);
}

startBtn.onclick = startCall;
stopBtn.onclick = stopCall;
textForm.onsubmit = (e) => {
  e.preventDefault();
  const txt = textInput.value.trim();
  if (!txt || !ws || ws.readyState !== 1) return;
  ws.send(JSON.stringify({ type: 'user_text', text: txt }));
  textInput.value = '';
};
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Web Server & CLI Entrypoint
# ---------------------------------------------------------------------------


async def handle_index(_request: web.Request) -> web.Response:
    return web.Response(text=CONSOLE_HTML, content_type="text/html")


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(max_msg_size=1024 * 1024)
    await ws.prepare(request)

    settings: Settings = request.app["settings"]
    whisper: WhisperModel | None = request.app["whisper"]
    session = LocalCallSession(settings, whisper=whisper, ws=ws, desk=request.app.get("supervisor"))

    async def _run_session():
        try:
            await session.run()
        except Exception:
            logger.exception("[ws] CallSession crashed")
            raise
        finally:
            if session._monitor:
                session._monitor.end()
            await ws.close()

    session_task = asyncio.create_task(_run_session(), name=f"call-{session.call_id}")

    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                if isinstance(session.media, BrowserWebSocketMedia):
                    session.media.note_inbound(msg.data)
                    await session.media._on_audio(msg.data, time.monotonic())
            elif msg.type == WSMsgType.TEXT:
                data = json.loads(msg.data)
                if data.get("type") == "user_text":
                    txt = str(data.get("text") or "").strip()
                    if txt:
                        now = time.monotonic()
                        session.emit(ev.SpeechStarted(t=now))
                        session.emit(ev.SpeechStopped(t=now))
                        session.emit(ev.FinalTranscript(t=now, text=txt, confidence=1.0))
            elif msg.type == WSMsgType.ERROR:
                logger.warning(f"[ws] socket error: {ws.exception()}")
                break
    finally:
        session.hangup("browser_disconnected")
        with contextlib.suppress(Exception):
            await asyncio.wait_for(session_task, timeout=10.0)
    return ws


async def run_web_console(settings: Settings) -> None:
    global _CARTESIA_PREFERRED_KEY
    whisper = (
        None
        if (settings.deepgram_api_key or settings.cartesia_api_key or settings.groq_api_key)
        else get_whisper_model()
    )
    deepgram_ok = False
    if settings.deepgram_api_key:
        with contextlib.suppress(Exception):
            async with httpx.AsyncClient(timeout=2.5) as probe:
                r = await probe.get(
                    "https://api.deepgram.com/v1/projects",
                    headers={"Authorization": f"Token {settings.deepgram_api_key}"},
                )
                deepgram_ok = r.status_code == 200
                if not deepgram_ok:
                    logger.warning(
                        f"[voice] Deepgram auth/project check returned HTTP {r.status_code}; fallback STT ready"
                    )
    provider = os.getenv("SAHAY_TTS_PROVIDER", TTS_PROVIDER).strip().lower()
    dg_tts_model = os.getenv("DEEPGRAM_TTS_MODEL", DEEPGRAM_TTS_MODEL).strip() or "aura-2-cordelia-en"
    cartesia_ok = False
    cartesia_keys = _cartesia_keys(settings.cartesia_api_key)
    if provider != "deepgram" and cartesia_keys:
        with contextlib.suppress(Exception):
            async with httpx.AsyncClient(timeout=2.5) as probe:
                for idx, key in enumerate(cartesia_keys, start=1):
                    r = await probe.post(
                        "https://api.cartesia.ai/tts/bytes",
                        headers={"X-API-Key": key, "Cartesia-Version": "2025-04-16"},
                        json={
                            "model_id": os.getenv("CARTESIA_TTS_MODEL", "sonic-3"),
                            "transcript": "Hi",
                            "voice": {"mode": "id", "id": settings.cartesia_voice_id},
                            "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 24000},
                        },
                    )
                    if r.status_code == 200:
                        cartesia_ok = True
                        _CARTESIA_PREFERRED_KEY = key
                        logger.info(f"[voice] Cartesia key #{idx} verified (HTTP 200; {len(cartesia_keys)} key(s) configured)")
                        break
                    if r.status_code in (401, 402, 403):
                        _CARTESIA_BLOCKED_UNTIL[key] = time.monotonic() + 60.0
                        logger.warning(f"[voice] Cartesia key #{idx} returned HTTP {r.status_code}; trying next key")
                if not cartesia_ok:
                    logger.warning(
                        f"[voice] No active Cartesia key available; using Neural EN/HI voices ({EDGE_VOICE_EN} / {EDGE_VOICE_HI})"
                    )
    deepgram_tts_ok = False
    if (provider == "deepgram" or not cartesia_ok) and settings.deepgram_api_key and deepgram_ok:
        deepgram_tts_ok = True
    stt_desc = (
        f"Deepgram {os.getenv('DEEPGRAM_MODEL', DEEPGRAM_MODEL)} ({os.getenv('DEEPGRAM_LANGUAGE', DEEPGRAM_LANGUAGE)})"
        if deepgram_ok
        else "Cartesia ink-whisper"
        if cartesia_ok
        else "Groq whisper-large-v3-turbo bilingual STT"
        if settings.groq_api_key
        else "local multilingual Whisper"
    )
    tts_desc = (
        f"Deepgram Aura ({dg_tts_model}, EN + Indic Neural hybrid)"
        if (deepgram_tts_ok and (provider == "deepgram" or not cartesia_ok))
        else f"Cartesia {os.getenv('CARTESIA_TTS_MODEL', 'sonic-3')} (speed={os.getenv('CARTESIA_TTS_SPEED', '1.04')}, voice={settings.cartesia_voice_id})"
        if cartesia_ok
        else f"Neural EN/HI ({EDGE_VOICE_EN} / {EDGE_VOICE_HI})"
        if edge_tts is not None
        else f"macOS say ({SAY_VOICE})"
    )
    mode_desc = "strict intake" if os.getenv("SAHAY_STRICT_VOICE_FLOW", "").strip() == "1" else "open conversational LLM + L1/L2/L3 safety"
    logger.info(f"[voice] STT={stt_desc} | TTS={tts_desc} | mode={mode_desc}")
    await tenant.load(settings.scheduling_api_base_url, settings.livekit_phone_number)
    if not os.getenv("ADAPTION_LOCAL_URL"):
        with contextlib.suppress(Exception):
            async with httpx.AsyncClient(timeout=0.4, trust_env=False) as probe:
                r = await probe.get("http://127.0.0.1:8185/health")
                if r.status_code == 200 and r.json().get("ready"):
                    os.environ["ADAPTION_LOCAL_URL"] = "http://127.0.0.1:8185"
                    logger.info("[safety] Adaption L2 local classifier enabled (http://127.0.0.1:8185)")
    if settings.groq_api_key:
        logger.info(f"[llm] Groq cloud streaming enabled (primary={settings.groq_model})")
    else:
        # Pre-warm Ollama KV cache with the exact compact Qwen prompt at startup.
        try:
            now = datetime.now(timezone.utc)
            clinic = tenant.current()
            prompt = _build_qwen_prompt(now, clinic)
            async with httpx.AsyncClient(base_url=OLLAMA_BASE_URL, timeout=60.0) as client:
                await client.post(
                    "/api/chat",
                    json={
                        "model": OLLAMA_MODEL,
                        "messages": [{"role": "system", "content": prompt}],
                        "stream": False,
                        "think": False,
                        "keep_alive": "30m",
                        "options": {"num_ctx": 8192, "num_predict": 1},
                    },
                )
                logger.info(f"[llm] Ollama model {OLLAMA_MODEL!r} KV cache pre-warmed")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[llm] Ollama preload warning: {exc}")

    app = web.Application()
    app["settings"] = settings
    app["whisper"] = whisper
    app.router.add_get("/", handle_index)
    app.router.add_get("/ws", handle_ws)
    SupervisorDesk(
        settings.scheduling_api_base_url, Path(__file__).resolve().parents[1] / ".env.supervisor"
    ).install(app)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, CONSOLE_HOST, CONSOLE_PORT)
    await site.start()
    logger.info(
        f"[console] Voice Agent Console live at http://{CONSOLE_HOST}:{CONSOLE_PORT}/"
    )
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


async def run_mic_session(settings: Settings) -> None:
    whisper = None if (settings.cartesia_api_key or settings.groq_api_key) else get_whisper_model()
    await tenant.load(settings.scheduling_api_base_url, settings.livekit_phone_number)
    session = LocalCallSession(settings, whisper=whisper, ws=None)
    logger.info("[console] Direct mic/speaker session starting — speak into your mic; Ctrl-C to stop.")
    try:
        await session.run()
    except asyncio.CancelledError:
        session.hangup("cancelled")
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Voice Agent Console (Ollama + Whisper + macOS say)")
    parser.add_argument("--mic", action="store_true", help="Run directly on laptop mic/speaker instead of browser console")
    args = parser.parse_args()

    load_dotenv(override=True)
    settings = load_settings()
    settings = replace(settings, mode="local")
    try:
        if args.mic:
            asyncio.run(run_mic_session(settings))
        else:
            asyncio.run(run_web_console(settings))
    except KeyboardInterrupt:
        logger.info("[console] stopped")


if __name__ == "__main__":
    main()
