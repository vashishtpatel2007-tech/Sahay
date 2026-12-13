"""Regressions for connected Cartesia sessions that return no speech."""

import asyncio
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture(scope="module")
def resilient_tts():
    pytest.importorskip("faster_whisper")
    console = Path(__file__).resolve().parents[1] / "scripts" / "local_voice_console.py"
    return runpy.run_path(str(console))["ResilientTTS"]


def fake_primary():
    return SimpleNamespace(
        _api_key="synthetic",
        _play=AsyncMock(),
        _end_utterance=AsyncMock(),
        _emit=Mock(),
        start=AsyncMock(),
        speak=AsyncMock(),
        cancel=AsyncMock(),
        aclose=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_fallback_replays_an_unheard_reply_and_drops_late_primary_audio(resilient_tts):
    primary = fake_primary()
    play = primary._play
    end = primary._end_utterance
    spoke = asyncio.Event()

    async def play_fallback(*args, **kwargs):
        spoke.set()

    fallback = SimpleNamespace(start=AsyncMock(), speak=AsyncMock(side_effect=play_fallback),
                               cancel=AsyncMock(), aclose=AsyncMock())
    adapter = resilient_tts(primary, lambda: fallback)
    adapter.FIRST_AUDIO_TIMEOUT_S = 0.01
    await adapter.start()
    try:
        await adapter.speak("question", "Which doctor would you prefer?", final=True)
        await primary._end_utterance("question")
        await asyncio.wait_for(spoke.wait(), timeout=1.0)
        await primary._play("question", b"late audio")
        end.assert_not_awaited()
        play.assert_not_awaited()
        primary.cancel.assert_awaited_once_with("question")
        fallback.speak.assert_awaited_once_with("question", "Which doctor would you prefer?", final=True)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_credit_error_switches_voice_before_no_audio_timeout(resilient_tts):
    primary = fake_primary()
    primary._api_key = "quota-test"
    spoke = asyncio.Event()

    async def play_fallback(*args, **kwargs):
        spoke.set()

    fallback = SimpleNamespace(start=AsyncMock(), speak=AsyncMock(side_effect=play_fallback),
                               cancel=AsyncMock(), aclose=AsyncMock())
    adapter = resilient_tts(primary, lambda: fallback)
    adapter.FIRST_AUDIO_TIMEOUT_S = 30
    await adapter.start()
    try:
        await adapter.speak("greeting", "Hi, how can I help?", final=True)
        primary._notify_error("greeting", "Generation stopped because this request ran out of credits.")
        await asyncio.wait_for(spoke.wait(), timeout=1)
        fallback.speak.assert_awaited_once_with("greeting", "Hi, how can I help?", final=True)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_primary_audio_or_caller_cancellation_prevents_fallback(resilient_tts):
    primary = fake_primary()
    play = primary._play
    end = primary._end_utterance
    factory = Mock()
    adapter = resilient_tts(primary, factory)
    adapter.FIRST_AUDIO_TIMEOUT_S = 0.01
    await adapter.start()
    try:
        await adapter.speak("normal", "Hello.", final=True)
        await primary._play("normal", b"pcm")
        await primary._end_utterance("normal")
        await adapter.speak("interrupted", "May I help?", final=True)
        await adapter.cancel("interrupted")
        await asyncio.sleep(0.03)
        play.assert_awaited_once_with("normal", b"pcm")
        end.assert_awaited_once_with("normal")
        factory.assert_not_called()
    finally:
        await adapter.aclose()


def test_open_mode_deepgram_nova3_and_l3_speech_sanitization(monkeypatch):
    pytest.importorskip("faster_whisper")
    console = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts" / "local_voice_console.py")
    )
    sanitize = console["_sanitize_model_text"]
    assert sanitize("<think>secret plan</think> Hi there! (Waiting for your response)") == "Hi there!"
    assert sanitize("Assistant: **Sure**, let me check...") == "Sure, let me check."
    assert sanitize("Is that correct?Yes, that's perfect. Please confirm.") == "Is that correct?"
    assert sanitize("Yes, that's correct. I'm sorry, that slot didn't go through.") == "I'm sorry, that slot didn't go through."
    assert sanitize("Does that sound right? Yes, that's correct. Let's try Tuesday.") == "Does that sound right? Let's try Tuesday."
    assert sanitize("कृपया कारण बताइए (जैसे चेक-अप, सिक-विज़िट आदि)") == "कृपया कारण बताइए"
    assert sanitize("Could you tell me their birthday (MM/DD/YYYY)?") == "Could you tell me their birthday?"

    same_hold = console["_has_same_turn_hold"]
    assert same_hold([
        {"role": "user", "content": "Dr. Vikram Menon"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "hold_slot", "input": {"slot_id": 1}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{}"}]},
    ]) is True
    assert same_hold([
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "hold_slot", "input": {"slot_id": 1}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{}"}]},
        {"role": "assistant", "content": "Shall I book that?"},
        {"role": "user", "content": "Yes, please."},
    ]) is False

    dg_cls = console["DeepgramBilingualSTT"]
    events = []
    dg = dg_cls("dg-key", events.append)
    assert dg._params["model"] == "nova-3"
    assert dg._params["language"] == "multi"
    assert "Ananya Rao" in dg._keyterms
    dg.on_speech_started()
    dg.on_speech_stopped()
    # Deepgram Finalize replies with from_finalize=True and speech_final=False; must flush immediately.
    dg._handle({
        "type": "Results",
        "is_final": True,
        "speech_final": False,
        "from_finalize": True,
        "channel": {"alternatives": [{"transcript": "Hello, I need an appointment today.", "confidence": 0.99}]},
    })
    assert any(type(e).__name__ == "FinalTranscript" and "appointment today" in e.text for e in events)

    # Open CallSession leaves voice_turn=None by default when SAHAY_STRICT_VOICE_FLOW is unset.
    monkeypatch.delenv("SAHAY_STRICT_VOICE_FLOW", raising=False)
    monkeypatch.setenv("CLINIC_PHI_HMAC_KEY", "test-hmac-key")
    from clinic_agent.config import Settings
    from clinic_agent.core import events as ev
    from clinic_agent.core.actions import Speak

    settings = Settings(
        mode="local",
        deepgram_api_key="dg-key",
        anthropic_api_key="",
        anthropic_model="",
        groq_api_key="groq-key",
        groq_model="qwen/qwen3.8-27b",
        cartesia_api_key="car-key",
        cartesia_voice_id="voice-1",
        livekit_url="",
        livekit_api_key="",
        livekit_api_secret="",
        livekit_phone_number="",
        scheduling_api_base_url="http://127.0.0.1:9",
    )
    session = console["LocalCallSession"](settings, ws=None)
    session.emit(ev.CallStarted(call_id="open-test", clinic_name="Milton Hospital"))
    # Drain CallStarted manually in reducer via _queue
    ev_cs = session._queue.get_nowait()
    assert ev_cs.voice_date == ""

    # Test L3 speech guard on open-mode Speak actions
    clean_speak = session._sanitize_open_speak(
        Speak(utterance_id="u1", text="Take Dolo 650 mg twice a day. Take Dolo 650 mg twice a day.", final=True)
    )
    assert "dolo" not in clean_speak.text.lower()
    premature = session._sanitize_open_speak(
        Speak(utterance_id="u2", text="Your appointment is confirmed! Reference ABCD1234.", final=True)
    )
    assert "confirmed" not in premature.text.lower()

    # Bilingual classifier keeps Hindi slot availability questions in schedule_appointment
    cls_events = []
    clf = console["LocalIntentClassifier"](emit=cls_events.append)
    clf.classify("डॉक्टर अनन्या राव के साथ सोमवार को कौन सा समय ख़ाली है?")
    assert cls_events and cls_events[-1].intent == "schedule_appointment"


def test_dynamic_style_corpus_retrieval_and_varied_greetings():
    from clinic_agent import style_corpus

    g1 = style_corpus.natural_greeting("Milton Hospital", "call-a")
    g2 = style_corpus.natural_greeting("Milton Hospital", "call-b")
    g3 = style_corpus.natural_greeting("Milton Hospital", "call-c")
    assert all("Milton Hospital" in greeting and "Sahay" in greeting and "automated AI assistant" in greeting
               for greeting in (g1, g2, g3))
    assert len({g1, g2, g3}) >= 2

    assert style_corpus.looks_hinglish("Haan bilkul, kal subah slot dekh lete hain.") is True
    assert style_corpus.looks_hinglish("Of course, tomorrow morning works.") is False

    hi_note = style_corpus.retrieve_style_note(
        [{"role": "user", "content": "Meri beti hostel mein hai, do din se tabiyat theek nahi hai."}],
        seed_key="c1",
    )
    assert "Hostel student" in hi_note or "Hindi" in hi_note
    assert "fresh" in hi_note.lower()

    en_note = style_corpus.retrieve_style_note(
        [{"role": "user", "content": "Hi, my mum needs an appointment and I missed yesterday's slot."}],
        seed_key="c2",
    )
    assert "Reference cadence" in en_note

    # Language switches follow the MOST RECENT turn immediately (Hindi -> English -> Kannada).
    switched_en = style_corpus.retrieve_style_note(
        [
            {"role": "user", "content": "एक appointment चाहिए था आज."},
            {"role": "assistant", "content": "जी बिल्कुल, आज के लिए देख लेती हूँ।"},
            {"role": "user", "content": "I want an appointment for my mother. She has stomach pain."},
        ],
        seed_key="c3",
    )
    assert "Indian English" in switched_en and "कर देती हूँ" not in switched_en

    switched_kn = style_corpus.retrieve_style_note(
        [
            {"role": "user", "content": "I want an appointment for my mother."},
            {"role": "assistant", "content": "Sure, may I have your mother's full name?"},
            {"role": "user", "content": "ಕನ್ನಡ ಬರುತ್ತಾ ನಿಮಗೆ?"},
        ],
        seed_key="c3",
    )
    assert "Kannada" in switched_kn
    assert style_corpus.detect_register("ಕನ್ನಡ ಬರುತ್ತಾ ನಿಮಗೆ?") == "Kannada-English (Roman)"


@pytest.mark.asyncio
async def test_cartesia_indic_language_tags_and_default_pace(monkeypatch):
    pytest.importorskip("faster_whisper")
    monkeypatch.delenv("CARTESIA_TTS_SPEED", raising=False)
    console = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts" / "local_voice_console.py")
    )
    tts_cls = console["SafeCartesiaTTS"]
    sent = []

    class FakeWs:
        async def send(self, payload: str) -> None:
            sent.append(payload)

    tts = tts_cls("car-key", "voice-1", AsyncMock(), AsyncMock(), AsyncMock(), lambda _: None)
    assert tts._speed == pytest.approx(1.04)
    compact = console["_compact_tool_result"]
    slim_raw = compact(
        "check_availability",
        '{"ok":true,"count":0,"slots":[],"next_available_slots":[{"slot_id":1,"provider_id":101,"provider_name":"Dr. Ananya Rao","specialty":"General Medicine","display_time":"Monday 9:30 AM","extra":"drop"}]}',
    )
    assert "next_available_slots" in slim_raw and '"extra"' not in slim_raw

    # SchedulingClient maps new_patient=True 403 cleanly so Sahay does not loop on DOB verification.
    from clinic_agent.scheduling_tools import SchedulingClient
    sc = SchedulingClient("http://127.0.0.1:9", call_id="c-403", clinic_slug="sahay-demo")
    async def fake_send(*args, **kwargs):
        return SimpleNamespace(status_code=403)
    sc._send = fake_send
    res_new = await sc.confirm_booking(
        hold_id="h1", patient_name="Shrish Patel", reason="checkup",
        date_of_birth="06/19/2021", new_patient=True, symptom_notes="checkup",
    )
    assert res_new["status"] == 403 and "new_patient_registration_required" in res_new["error"]
    await sc.aclose()
    tts._ws = FakeWs()
    await tts._send_cartesia("c-kn", "ಹೌದು, ಸ್ವಲ್ಪ ಕನ್ನಡ ಬರುತ್ತದೆ!", final=True)
    await tts._send_cartesia("c-hi", "जी बिल्कुल, देख लेती हूँ।", final=True)
    await tts._send_cartesia("c-en", "Sure, let me check.", final=True)

    import json as _json
    langs = [_json.loads(item)["language"] for item in sent]
    assert langs == ["kn", "hi", "en"]

    clf_events = []
    clf = console["LocalIntentClassifier"](emit=clf_events.append)
    clf.classify("ಆಸ್ಪತ್ರೆ ಯಾವಾಗ ಓಪನ್ ಇದೆ?")
    assert clf_events and clf_events[-1].intent == "hours_location"
    # Passive/explanatory question about a cancellation must NOT switch intent to cancel_appointment.
    clf.classify("Why did the booking get canceled?")
    assert clf_events[-1].intent == "schedule_appointment"
    clf.classify("Please cancel my appointment")
    assert clf_events[-1].intent == "cancel_appointment"

    # Open-mode reducer keeps an in-flight confirm_booking write alive when trailing chatter arrives.
    from clinic_agent.core.reducer import reduce
    from clinic_agent.core.state import CallState, Phase
    pending_state = CallState(
        phase=Phase.TOOL_WAIT,
        messages=(
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tc-write", "name": "confirm_booking", "input": {}}]},
        ),
        pending_tools=("tc-write",),
        committed_tool_ids=("tc-write",),
    )
    after_chatter, actions = reduce(pending_state, console["ev"].FinalTranscript(t=1.0, text="Thank you.", confidence=1.0))
    assert after_chatter.pending_tools == ("tc-write",)
    assert actions == []

    # _FastSchedulingClient fetches requested date + earliest upcoming slots in parallel.
    fast_cls = console["_FastSchedulingClient"]
    client = fast_cls("http://127.0.0.1:9", call_id="c-fast", clinic_slug="sahay-demo")
    calls_made = []
    async def fake_parent_get(self, *, date=None, reason=None, provider_id=None):
        calls_made.append(date)
        if date == "2026-12-12":
            return {"ok": True, "count": 0, "slots": []}
        return {"ok": True, "count": 1, "slots": [{"slot_id": 1, "display_time": "Monday 9:30 AM"}]}
    monkeypatch.setattr(console["SchedulingClient"], "get_availability", fake_parent_get)
    merged = await client.get_availability(date="2026-12-12")
    assert set(calls_made) == {"2026-12-12", None}
    assert merged["count"] == 0 and len(merged["next_available_slots"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("combined", "utterance", "label", "booking", "escalates"),
    [
        ("Yes. I'm not feeling well.", "I'm not feeling well.", "URGENT", True, False),
        ("I don't feel well.", "I don't feel well.", "URGENT", True, False),
        ("I feel worse. I'm not feeling well.", "I'm not feeling well.", "URGENT", True, True),
        ("I'm not feeling well.", "I'm not feeling well.", "EMERGENCY", True, True),
        ("I'm not feeling well.", "I'm not feeling well.", "URGENT", False, True),
    ],
)
async def test_l2_vague_booking_reason_does_not_trigger_urgent_handoff(
    combined, utterance, label, booking, escalates
):
    from dataclasses import replace

    from clinic_agent.core.state import CallState
    from clinic_agent.intents import Intent

    pytest.importorskip("faster_whisper")
    console = Path(__file__).resolve().parents[1] / "scripts" / "local_voice_console.py"
    session_class = runpy.run_path(str(console))["LocalCallSession"]
    session = session_class.__new__(session_class)
    session.state = replace(CallState(), intent=Intent.SCHEDULE_APPOINTMENT if booking else None)
    session._safety = SimpleNamespace(
        async_inspect_caller_turn=AsyncMock(
            return_value=SimpleNamespace(staff_cue=True, l2_label=label, l2_source="test", l2_latency_ms=1)
        )
    )
    session._closed = asyncio.Event()
    session._monitor = Mock()
    session._l2_seq = 1
    session._seq = 0
    session._queue = asyncio.Queue()
    session._escalated_tier = None
    session._pending_safety_reply = None
    session._clinic = SimpleNamespace(timezone="Asia/Kolkata")

    await session._run_l2_async(combined, seq=1, raw_text=utterance)

    if escalates:
        session._monitor.escalate.assert_called_once_with(emergency=(label == "EMERGENCY"))
        assert session._escalated_tier == label
        assert not session._queue.empty()
        if label == "URGENT":
            assert "flagged this for our hospital staff" in session._pending_safety_reply
        else:
            assert "ambulance now" in session._pending_safety_reply
            assert "asked our team to join" in session._pending_safety_reply
    else:
        session._monitor.escalate.assert_not_called()
        assert session._escalated_tier is None
        assert session._queue.empty()


@pytest.mark.asyncio
async def test_silent_secondary_cartesia_is_recovered_after_primary_start_failure(resilient_tts, monkeypatch):
    class BackupCartesia(SimpleNamespace):
        pass

    primary = fake_primary()
    primary.start.side_effect = RuntimeError("voice unavailable")
    secondary = BackupCartesia(**vars(fake_primary()))
    fallback = SimpleNamespace(start=AsyncMock(), speak=AsyncMock(), cancel=AsyncMock(), aclose=AsyncMock())
    heard = asyncio.Event()

    async def speak(*args, **kwargs):
        heard.set()

    fallback.speak.side_effect = speak
    monkeypatch.setitem(resilient_tts.__init__.__globals__, "SafeCartesiaTTS", BackupCartesia)
    voice = resilient_tts(primary, lambda: secondary, lambda: fallback)
    voice.FIRST_AUDIO_TIMEOUT_S = 0.01
    await voice.start()
    try:
        await voice.speak("one", "I can help.", final=False)
        await voice.speak("one", "Which day works?", final=False)
        await voice.speak("one", "", final=True)
        await secondary._end_utterance("one")
        await asyncio.wait_for(heard.wait(), 1)
        fallback.speak.assert_awaited_once_with("one", "I can help. Which day works?", final=True)
        secondary.cancel.assert_awaited_once_with("one")
    finally:
        await voice.aclose()
