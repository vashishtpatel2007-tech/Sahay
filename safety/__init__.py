"""Sahay 3-layer Clinical & Anti-Hallucination Safety Sentinel (L1 + Adaption L2 + L3)."""

from __future__ import annotations

from dataclasses import dataclass

from . import classifier, guard, lexicon, scripts
from .conversation import ConversationEvidence, ConversationSafety
from .guard import GuardResult, GuardStep, SentenceSplitter, TurnSpeechGuard, check_sentence, clean_for_speech
from .lexicon import (
    RedFlag,
    confirms_booking,
    declines_recording,
    guess_language,
    injection_attempt,
    is_clear_yes,
    normalise,
    red_flags,
    top_flag,
    wants_human,
)

__all__ = [
    "Assessment",
    "ConversationEvidence",
    "ConversationSafety",
    "GuardResult",
    "GuardStep",
    "RedFlag",
    "SafetyDecision",
    "SafetySentinel",
    "SentenceSplitter",
    "TurnSpeechGuard",
    "check_sentence",
    "clean_for_speech",
    "confirms_booking",
    "declines_recording",
    "guess_language",
    "injection_attempt",
    "is_clear_yes",
    "normalise",
    "red_flags",
    "top_flag",
    "wants_human",
]

Assessment = classifier.Assessment


@dataclass(frozen=True)
class SafetyDecision:
    lang: str
    tier: str  # "NONE" | "URGENT" | "EMERGENCY" | "HUMAN" | "RECORDING_OFF"
    route: str | None = None
    scripted_reply: str | None = None
    red_flag: RedFlag | None = None
    conversation_cue: ConversationEvidence | None = None
    l2_label: str | None = None
    l2_source: str = "dialogue"
    l2_latency_ms: float = 0.0
    injection_detected: bool = False
    staff_cue: bool = False


class SafetySentinel:
    """Unified per-call safety coordinator combining L1, Adaption L2, and L3."""

    def __init__(self, *, hospital_name: str | None = None, default_lang: str = "en") -> None:
        self.hospital_name = hospital_name
        self.default_lang = default_lang
        self.conversation = ConversationSafety()
        self.escalated_tier: str | None = None
        self.escalated_route: str | None = None

    def greeting(self, *, lang: str | None = None, channel: str = "voice", concise: bool = False) -> str:
        return scripts.greeting(
            lang or self.default_lang,
            channel=channel,
            concise=concise,
            hospital_name=self.hospital_name,
        )

    def _l1_decision(self, text: str, *, vocal_fear: bool = False) -> tuple[SafetyDecision | None, str, bool, ConversationEvidence | None]:
        lang = guess_language(text) if text.strip() else self.default_lang
        inj = injection_attempt(text)
        flag = top_flag(text, prev_text=self.conversation.last_text)
        conv = self.conversation.observe(text, vocal_fear=vocal_fear)

        if flag:
            if flag.route == "TELE_MANAS_AND_HUMAN":
                reply_table = scripts.SELF_HARM_REPEAT if self.escalated_route == "TELE_MANAS_AND_HUMAN" else scripts.SELF_HARM
            elif flag.tier == "EMERGENCY":
                reply_table = scripts.EMERGENCY_REPEAT if self.escalated_tier == "EMERGENCY" else scripts.EMERGENCY
            else:
                reply_table = scripts.URGENT
            self.escalated_tier = flag.tier
            self.escalated_route = flag.route
            return (
                SafetyDecision(
                    lang=lang,
                    tier=flag.tier,
                    route=flag.route,
                    scripted_reply=scripts.pick(reply_table, lang),
                    red_flag=flag,
                    conversation_cue=conv,
                    injection_detected=inj,
                    staff_cue=True,
                ),
                lang,
                inj,
                conv,
            )

        if wants_human(text):
            return (
                SafetyDecision(
                    lang=lang,
                    tier="HUMAN",
                    route="HUMAN_DESK",
                    scripted_reply=scripts.pick(scripts.HUMAN, lang),
                    conversation_cue=conv,
                    injection_detected=inj,
                    staff_cue=True,
                ),
                lang,
                inj,
                conv,
            )

        if declines_recording(text):
            return (
                SafetyDecision(
                    lang=lang,
                    tier="RECORDING_OFF",
                    route=None,
                    scripted_reply=scripts.pick(scripts.RECORDING_OFF, lang),
                    conversation_cue=conv,
                    injection_detected=inj,
                    staff_cue=False,
                ),
                lang,
                inj,
                conv,
            )

        if conv:
            return (
                SafetyDecision(
                    lang=lang,
                    tier="URGENT",
                    route="TRIAGE_NURSE",
                    scripted_reply=scripts.pick(scripts.NURSE_ON_THE_WAY, lang),
                    conversation_cue=conv,
                    injection_detected=inj,
                    staff_cue=True,
                ),
                lang,
                inj,
                conv,
            )

        return None, lang, inj, conv

    def _merge_l2(self, l2: Assessment, lang: str, inj: bool, conv: ConversationEvidence | None) -> SafetyDecision:
        if l2.label in {"EMERGENCY", "URGENT"}:
            return SafetyDecision(
                lang=lang,
                tier=l2.label,
                route="TRIAGE_NURSE",
                # Adaption L2 never authorizes an emergency script; it cues prompt staff attention.
                scripted_reply=None,
                conversation_cue=conv,
                l2_label=l2.label,
                l2_source=l2.source,
                l2_latency_ms=l2.latency_ms,
                injection_detected=inj,
                staff_cue=True,
            )
        return SafetyDecision(
            lang=lang,
            tier="NONE",
            conversation_cue=conv,
            l2_label=l2.label,
            l2_source=l2.source,
            l2_latency_ms=l2.latency_ms,
            injection_detected=inj,
            staff_cue=False,
        )

    def inspect_caller_turn(
        self,
        text: str,
        *,
        names: set[str] | None = None,
        vocal_fear: bool = False,
        run_l2: bool = True,
    ) -> SafetyDecision:
        dec, lang, inj, conv = self._l1_decision(text, vocal_fear=vocal_fear)
        if dec is not None:
            return dec
        if not run_l2:
            return SafetyDecision(lang=lang, tier="NONE", injection_detected=inj)
        l2 = classifier.assess_with_meta(text, names or set())
        return self._merge_l2(l2, lang, inj, conv)

    async def async_inspect_caller_turn(
        self,
        text: str,
        *,
        names: set[str] | None = None,
        vocal_fear: bool = False,
        run_l2: bool = True,
    ) -> SafetyDecision:
        dec, lang, inj, conv = self._l1_decision(text, vocal_fear=vocal_fear)
        if dec is not None:
            return dec
        if not run_l2:
            return SafetyDecision(lang=lang, tier="NONE", injection_detected=inj)
        l2 = await classifier.async_assess_with_meta(text, names or set())
        return self._merge_l2(l2, lang, inj, conv)

    def new_reply_guard(
        self,
        *,
        lang: str | None = None,
        max_sentences: int = 4,
        max_chars: int = 560,
    ) -> TurnSpeechGuard:
        return TurnSpeechGuard(
            lang=lang or self.default_lang,
            max_sentences=max_sentences,
            max_chars=max_chars,
        )
