"""Dynamic style retrieval and natural greeting variation backed by the 30,000-conversation corpus."""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from .tenant import SAHAY_ASSISTANT_NAME

_CORPUS_PATH = Path(__file__).resolve().parent / "data" / "receptionist_style_corpus.json"
_TOKEN_RE = re.compile(r"[a-zA-Z0-9\u0900-\u097f\u0b80-\u0bff\u0c00-\u0cff']+")
_DEVA_RE = re.compile(r"[\u0900-\u097f]")
_KN_RE = re.compile(r"[\u0c80-\u0cff]")
_TA_RE = re.compile(r"[\u0b80-\u0bff]")
_TE_RE = re.compile(r"[\u0c00-\u0c7f]")

_HINGLISH_MARKERS = frozenset({
    "haan", "han", "nahi", "nahin", "kya", "hai", "hain", "karna", "kariye", "kijiye",
    "chahiye", "chahte", "aap", "aapka", "aapki", "mera", "meri", "mere", "kal", "aaj",
    "parso", "subah", "shaam", "yaar", "bhai", "behen", "beti", "beta", "mummy", "papa",
    "tabiyat", "dikha", "dikhana", "batao", "batayiye", "samajh", "zaroor", "bilkul",
    "theek", "thik", "pehle", "pehli", "paise", "kat", "gaye", "mujhe", "hum", "unko",
    "unke", "unki", "woh", "abhi", "se", "mein", "pe", "ke", "ko", "ki", "ka", "toh",
})
_KN_MARKERS = frozenset({"sigutta", "beka", "beku", "aagutta", "naale", "madi", "maadi", "alli", "idhe", "ide", "barutta", "yavaga", "samaya", "hegidira"})
_TA_MARKERS = frozenset({"venum", "panna", "mudiyadhu", "aacha", "irukku", "annan", "thambi", "illaama"})
_TE_MARKERS = frozenset({"kavala", "cheyandi", "ippude", "undi", "vachindi", "nanna", "raavacha", "kosam"})

_CONVERSATIONAL_VIBES = (
    "warm, neighborly, and genuine — react briefly in your own fresh words before moving cleanly to one easy question",
    "relaxed, friendly, and conversational — sound like a real front-desk friend using natural everyday Indian speech",
    "upbeat, crisp, and attentive — vary acknowledgments naturally ('Got it', 'अच्छा ठीक है', 'Sure thing') and never sound rehearsed",
    "empathetic, calm, and personal — once you know the caller's name, use their first name naturally in follow-ups",
    "brisk, helpful, and easygoing — keep questions light, direct, and effortless to answer in one breath",
    "caring and human — validate how they feel briefly and guide them smoothly step by step without repetitive phrasing",
    "natural Hinglish/English conversational flow — keep clinic words like appointment, slot, department, doctor, time in everyday English",
)

_GREETING_TEMPLATES = (
    "Hi, you've reached {clinic_name}! I'm {assistant_name}, your automated AI assistant. Tell me, how can I help today?",
    "Hello, welcome to {clinic_name}. I'm {assistant_name}, an automated AI assistant. What brings you in?",
    "Hey there, thanks for calling {clinic_name}! You're talking with {assistant_name}, our automated AI assistant. How can I help?",
    "Hi! Thanks for calling {clinic_name}. I'm {assistant_name}, your automated AI assistant. What can I do for you today?",
    "Namaste, {clinic_name}! मैं {assistant_name}, आपकी automated AI assistant बोल रही हूँ. बताइए, कैसे मदद करूँ?",
    "Hello, {clinic_name}. I'm {assistant_name}, your automated AI assistant. How can I help today?",
)


def _tokens(text: str) -> set[str]:
    return {tok.casefold() for tok in _TOKEN_RE.findall(text or "") if len(tok) >= 2}


@lru_cache(maxsize=1)
def _load_corpus() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not _CORPUS_PATH.is_file():
        return [], []
    try:
        data = json.loads(_CORPUS_PATH.read_text(encoding="utf-8"))
        workflows = list(data.get("workflows") or [])
        scenarios = list(data.get("scenarios") or [])
        for w in workflows:
            w["_toks"] = _tokens(f"{w.get('title', '')} {w.get('expected', '')} {w.get('excerpt', '')}")
        for s in scenarios:
            s["_toks"] = _tokens(
                f"{s.get('category', '')} {s.get('scenario', '')} {s.get('expected', '')} {s.get('excerpt', '')}"
            )
        return workflows, scenarios
    except Exception:  # noqa: BLE001
        return [], []


def detect_register(text: str) -> str:
    """Detect caller language register matching the corpus categories."""
    raw = text or ""
    if _DEVA_RE.search(raw):
        return "Hindi / Hinglish (Roman)"
    if _KN_RE.search(raw):
        return "Kannada-English (Roman)"
    if _TA_RE.search(raw):
        return "Tamil-English (Roman)"
    if _TE_RE.search(raw):
        return "Telugu-English (Roman)"
    words = _tokens(raw)
    if len(words & _KN_MARKERS) >= 1:
        return "Kannada-English (Roman)"
    if len(words & _TA_MARKERS) >= 1:
        return "Tamil-English (Roman)"
    if len(words & _TE_MARKERS) >= 1:
        return "Telugu-English (Roman)"
    if len(words & _HINGLISH_MARKERS) >= 2:
        return "Hindi / Hinglish (Roman)"
    return "Indian English"


def looks_hinglish(text: str) -> bool:
    """True when text contains Devanagari or clear Roman Hinglish speech."""
    if _DEVA_RE.search(text or ""):
        return True
    words = _tokens(text)
    hits = words & _HINGLISH_MARKERS
    # Require >= 2 Hindi markers (or 1 distinctive conversational word alongside >= 2 total words)
    strong = words & {"zaroor", "bilkul", "namaste", "theek", "chahiye", "batayiye", "dhanyavaad", "haan", "nahi"}
    return len(hits) >= 2 or (len(strong) >= 1 and len(words) >= 3)


def natural_greeting(clinic_name: str, seed_key: str = "") -> str:
    """Pick a fresh, warm, AI-disclosure-compliant opening varied per call."""
    digest = hashlib.blake2b((seed_key or clinic_name).encode("utf-8"), digest_size=2).digest()
    idx = int.from_bytes(digest, "big") % len(_GREETING_TEMPLATES)
    return _GREETING_TEMPLATES[idx].format(clinic_name=clinic_name, assistant_name=SAHAY_ASSISTANT_NAME)


def retrieve_style_note(
    messages: list[dict[str, Any]],
    *,
    seed_key: str = "",
    preferred_language: str = "",
) -> str:
    """Return a compact (~110 token) dynamic conversational tone & corpus reference cue."""
    user_texts = [
        m["content"]
        for m in reversed(messages)
        if m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].strip()
    ][:2]
    if not user_texts:
        return ""

    latest = user_texts[0]
    combined = " ".join(user_texts)
    # Match the language of the caller's MOST RECENT turn immediately (never stay stuck in an earlier turn's language).
    register = detect_register(latest)
    if register == "Indian English":
        pref = (preferred_language or "").strip()
        if pref and pref != "en-IN" and len(latest.split()) <= 5 and not re.search(
            r"\b(?:english|hours|timings|doctors|when|what|where|how|why|book|schedule|reschedule|cancel|appointment)\b",
            latest,
            re.I,
        ):
            if pref.startswith("hi"):
                register = "Hindi / Hinglish (Roman)"
            elif pref.startswith("kn"):
                register = "Kannada-English (Roman)"
            elif pref.startswith("ta"):
                register = "Tamil-English (Roman)"
            elif pref.startswith("te"):
                register = "Telugu-English (Roman)"
    query_toks = _tokens(combined)
    workflows, scenarios = _load_corpus()

    seed_bytes = hashlib.blake2b(
        f"{seed_key}:{len(messages)}:{latest[:24]}".encode("utf-8"), digest_size=2
    ).digest()
    vibe_idx = int.from_bytes(seed_bytes, "big") % len(_CONVERSATIONAL_VIBES)
    vibe = _CONVERSATIONAL_VIBES[vibe_idx]

    best_wf = None
    best_wf_score = 0
    for wf in workflows:
        score = len(query_toks & wf.get("_toks", set()))
        if register.startswith("Hindi") and any(k in wf.get("excerpt", "").lower() for k in ("haan", "theek", "samajh", "bilkul", "zaroor")):
            score += 2
        if score > best_wf_score:
            best_wf_score = score
            best_wf = wf

    best_sc = None
    best_sc_score = -1
    for sc in scenarios:
        score = len(query_toks & sc.get("_toks", set()))
        if sc.get("language") == register:
            score += 3
        if score > best_sc_score:
            best_sc_score = score
            best_sc = sc

    lines = [
        "STYLE & TONE CUES (think freshly like a real human friend every turn — NEVER repeat fixed templates):",
        f"- Vibe: {vibe}. Use their first name naturally once learned ('What is your date of birth, Vashisht?' / 'ठीक है Khan...'). 1 short question max/turn.",
    ]
    if register == "Hindi / Hinglish (Roman)":
        lines.append(
            f"- Reply ONLY in natural everyday Indian Hinglish as {SAHAY_ASSISTANT_NAME} "
            "('जी, किस डॉक्टर या department के लिए चाहिए?', 'सुबह 9:50 या 10:10, कौन-सा time ठीक रहेगा?', "
            "'आपकी date of birth क्या है?', 'ठीक है, क्या ये आपकी पहली visit है?'). "
            "Keep clinic words (appointment, slot, department, doctor, time, date of birth, confirm, front desk, General Medicine, Cardiology) in everyday English — NEVER stiff Shuddh Hindi like 'उपलब्ध अपॉइंटमेंट', 'कार्डियोलॉजी', or 'जन्म तिथि', and NO parens."
        )
    elif register == "Kannada-English (Roman)":
        lines.append("- Reply briefly in natural spoken Kannada right now (never snap back to English even on English tool results).")
    elif register != "Indian English":
        lines.append(f"- Reply warmly in natural {register.split('-')[0]} matching the caller.")
    else:
        lines.append(
            "- CRITICAL LANGUAGE MATCH: Caller's latest message is in ENGLISH right now — "
            "reply ONLY in crisp, friendly everyday Indian English (NEVER switch into Hindi/Devanagari just because a name or earlier turn had Hindi words!). "
            "Reflect concerns warmly and vary your phrasing every turn."
        )

    if best_wf and best_wf_score >= 2:
        lines.append(f"- Reference cadence ({best_wf['title']}): {best_wf['excerpt'][:105]}")
    elif best_sc:
        lines.append(f"- Reference cadence ({best_sc['scenario']} / {best_sc['language']}): {best_sc['excerpt'][:105]}")
    return "\n".join(lines)
