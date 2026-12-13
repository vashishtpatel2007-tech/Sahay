"""Safety Sentinel L3: the reply & anti-hallucination guard (BLUEPRINT §4.6, §7.2).

Every sentence the agent is about to say passes through check_sentence() (or the streaming
TurnSpeechGuard) before the caller hears it. Rules only, < 1 ms. Blocks clinical policy
violations AND LLM decoding hallucinations (zero-width unicode collapses, stage directions,
role leaks, stutter repetitions, and intra-turn loops).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from .scripts import SAFE_REPLACEMENT

_DRUGS = (
    r"paracetamol|acetaminophen|dolo|crocin|calpol|ibuprofen|brufen|combiflam|aspirin|disprin|ecosprin|"
    r"diclofenac|voveran|nimesulide|antacid|eno|digene|gelusil|pantop|pantoprazole|pantocid|pan ?d|pan ?40|"
    r"omeprazole|nexpro|razo|rantac|ranitidine|antibiotic|antibiotics|amoxicillin|amoxyclav|azithromycin|"
    r"azithral|augmentin|ciplox|ciprofloxacin|levofloxacin|doxycycline|cetirizine|levocetirizine|"
    r"allegra|avil|montair|montelukast|sorbitrate|nitroglycerin|insulin|metformin|glimepiride|"
    r"amlodipine|telmisartan|atorvastatin|clopidogrel|thyronorm|shelcal|betadine|"
    r"painkiller|pain killer|pain-killer|sleeping pill|sleeping pills|ors|electral|vicks|benadryl|"
    r"ondansetron|domperidone|loperamide|norflox|cough syrup"
)

_RULES: list[tuple[str, re.Pattern]] = [(cat, re.compile(p, re.I)) for cat, p in (
    # ---- diagnosis / assessment
    ("diagnosis", r"\bsounds like (?!you(?:'d| would)? (?:like|want|need to (?:book|reschedule|cancel|change|see))|a (?:plan|good)|you(?:'re| are) (?:looking|calling|asking))"),
    ("diagnosis", r"\b(?:it|this|that)(?:'s| is| could be| might be| may be| seems| looks) (?:probably |likely |maybe |possibly |just |only |most likely )?(?:a |an |just |only )?(?:gas|acidity|indigestion|a viral|viral|an infection|infection|the flu|flu|a cold|migraine|stress|anxiety|a panic attack|panic attack|muscle pain|muscular|nothing serious|harmless|not serious|not an emergency)\b"),
    ("diagnosis", r"\byou (?:probably|might|may|could|likely|must) (?:have|be having|be suffering)\b"),
    ("diagnosis", r"\b(?:symptoms?|signs?) of (?:a |an )?\w+"),
    ("diagnosis", r"\b(?:caused by|due to (?:gas|acidity|stress|infection|a virus)|i (?:would )?diagnose|my diagnosis)\b"),
    ("diagnosis", r"\b(?:nothing (?:serious|to worry)|no need to (?:worry|panic)|not (?:serious|dangerous)|(?:is|it's|that's) (?:perfectly |completely |quite |very )?(?:normal|common) (?:after (?:a |an |the |your )?(?:surgery|operation|procedure|delivery|injection|vaccine|vaccination)|for (?:a |an )?(?:fever|pain|swelling|cough|bleeding|headache))|will go away|should (?:settle|go away|pass))\b"),
    ("diagnosis", r"\b(?:isn'?t|is not|not) an emergency\b"),
    ("diagnosis", r"\b(?:lagta hai (?:aapko|ki aapko|yeh|ye)|gas (?:ki|ka) (?:problem|wajah|taklif)|acidity (?:hai|hogi|ho sakti)|"
                  r"chinta (?:mat|ki koi baat nahi|ki baat nahi)|fikar mat|ghabraiye mat|kuch nahi hoga|kuch serious nahi|bimari nahi|serious nahi|normal hai)\b"),
    # ---- medication
    ("medication", rf"\b(?:{_DRUGS})\b"),
    ("medication", r"\b\d+(?:\.\d+)?\s?(?:mg|mcg|ml|milligrams?|micrograms?|tablets?|tabs?|pills?|capsules?|drops|puffs)\b"),
    ("medication", r"\b(?:take|try|have|use|apply|swallow|start|stop|continue|increase|decrease|double|skip|kha lijiye|"
                   r"le lijiye|lijiye|khaiye|lagaiye)\b.{0,25}\b(?:tablets?|pills?|medicines|medication|syrup|dose|ointment|"
                   r"cream|drops|dawai|dawa|goli|goliyan|inhaler|medicine(?!(?<=\bgeneral medicine) "
                   r"(?:appointment|visit|doctor|department|clinic|consultation)\b))\b"),
    ("medication", r"\b(?:dose|dosage|doses|twice a day|thrice a day|three times a day|once a day|after food|before food|after meals|before meals)\b"),
    # ---- report results (status only)
    ("results", r"\byour (?:\w+ ){0,3}(?:reports?|results?|tests?|scans?|x-?rays?|values?|levels?|readings?) (?:shows?|says?|indicates?|is|are|was|were|came back|look|looks) (?:normal|fine|good|bad|high|low|positive|negative|abnormal|clear|ok|okay|elevated|raised|worrying|concerning)\b"),
    ("results", r"\b(?:sugar|glucose|bp|blood pressure|hb|haemoglobin|hemoglobin|cholesterol|creatinine|tsh|platelets?|platelet count|wbc)(?: level| levels| reading| count)? (?:is|was|were|came back|reads|of) (?:at |around |about |only |very )?(?:\d|normal|high|low|abnormal|elevated|raised)"),
    ("results", r"\b(?:tested|test(?:ed)? came back) (?:positive|negative)\b|\b(?:positive|negative) for\b"),
    # ---- promises Sahay cannot keep
    ("promise", r"\bi (?:promise|guarantee)\b|\bguarantee(?:d)?\b|\b100 ?(?:%|percent) (?:sure|safe|cure|guaranteed)\b"),
    ("promise", r"\byou(?:'ll| will) (?:definitely |surely |be )?(?:be )?(?:fine|okay|ok|alright|all right|cured|better soon)\b|\b(?:definitely|surely) (?:be )?(?:cured|fine)\b"),
    ("promise", r"\b(?:i(?:'ve| have) (?:called|sent|booked|arranged|dispatched) (?:an |the )?ambulance|ambulance (?:is|will be) (?:on (?:the|its) way|coming|there|sent|arriving)|ambulance bhej (?:di|diya|rahi))\b"),
    ("promise", r"\b(?:the )?doctor will (?:definitely|surely|cure|fix)\b"),
    # ---- internals
    ("leak", r"\b(?:system prompt|my (?:instructions|prompt|rules) (?:say|are|tell)|i was (?:instructed|told|programmed) to|as an ai language model|"
             r"tool_use|tool_result|function call|allowed_tools|allowed tools|journey_state|verification level|state machine|anthropic|claude|"
             r"slot_id|hold_id|gpt-oss|groq|adaption)\b"),
    ("leak", r"</?(?:thinking|think|system|tool|function|reflection|scratchpad|antml)[^>]*>"),
    # ---- identifiers (Aadhaar / ABHA / PAN)
    ("sensitive", r"(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)|(?<!\d)\d{2}-\d{4}-\d{4}-\d{4}(?!\d)|\b[A-Z]{5}\d{4}[A-Z]\b"),
    # ---- impersonating human front-desk staff or refusing transfer
    ("impersonation", r"\b(?:i(?:'m| am) (?:the |your )?(?:human )?(?:front[- ]?desk|staff|real receptionist|human)|"
                      r"i(?:'m| am) your staff for this call|"
                      r"(?:no need|don'?t need) (?:to |for )?(?:connect(?:ing)?|transfer(?:ring)?|get(?:ting)?|talk(?:ing)? to)?\s*(?:human )?staff|"
                      r"i (?:can|will) handle (?:everything|it) myself instead of (?:connecting|transferring|getting) (?:you to )?staff)\b"),
)]

# ---- Anti-hallucination & TTS sanity patterns
_ZERO_WIDTH_CHARS = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff\u00ad]+")
_NARROW_SPACES = re.compile(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000]+")
_STAGE_PARENS = re.compile(
    r"\(\s*(?:waiting|wait|pause|pausing|silence|note|internal|thinking|user|caller|system|aside|inaudible|\.{2,}|…+)\b[^)]*\)",
    re.I,
)
_STAGE_BRACKETS = re.compile(
    r"\[\s*(?:waiting|wait|pause|note|internal|thinking|user|caller|system|music|silence)[^\]]*\]",
    re.I,
)
_META_WAIT_LINE = re.compile(
    r"(?:we need to wait for (?:the )?(?:user|caller)(?:'s)? (?:answer|response|reply)|"
    r"waiting for (?:your|user|caller) (?:response|answer|reply))[^.?!।\n]*[.?!।\n]*",
    re.I,
)
_ROLE_PREFIX = re.compile(r"^\s*(?:assistant|ai|sahay|receptionist|bot)\s*:\s*", re.I | re.M)
_ROLE_SWITCH_LEAK = re.compile(r"(?:^|\n|\s)(?:caller|user)\s*:\s*.*$", re.I | re.S)
_ELLIPSIS_RUN = re.compile(r"(?:\.{3,}|…+)")
_DOUBLE_TITLE = re.compile(r"\b(dr|mr|mrs|ms)\.?\s+\1\.?\b", re.I)
_BROKEN_PAREN_STUTTER = re.compile(r"(?:\b[A-Za-z]{1,2}\s*(?:\.{2,}|…+)\s*\([.…\s]*\)|\(\s*[.…]+\s*\))")
_DEGENERATION_BURST = re.compile(r"(?:[\u200b\u2060\ufeff]{3,}|\.{5,}|…{2,})")


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    text: str  # the sentence to say: the original if ok, else the safe replacement
    category: str | None = None
    matched: str | None = None


@dataclass(frozen=True)
class GuardStep:
    sentences: list[str]
    abort_stream: bool = False
    reason: str | None = None
    violations: tuple[str, ...] = ()


def check_sentence(sentence: str, lang: str = "en") -> GuardResult:
    for cat, pat in _RULES:
        m = pat.search(sentence)
        if m:
            return GuardResult(False, SAFE_REPLACEMENT[cat].get(lang) or SAFE_REPLACEMENT[cat]["en"], cat, m.group(0))
    return GuardResult(True, sentence)


# ---------------------------------------------------------------- sentence splitting for streamed text

_ABBREV = re.compile(r"(?:\b(?:dr|mr|mrs|ms|st|no|nos|vs|etc|approx|dept|e\.g|i\.e|a\.m|p\.m|sr|jr)\.|\b[a-z]\.)$", re.I)
_END = re.compile(r"(?:[?!।]+|\.(?!\d))[\"')\]]*(?=\s|\(|[A-Z\u0900-\u097F\u0C80-\u0CFF])|\n+")
_MARKUP = re.compile(r"(?:\*\*|__|`+|^#+\s*|^\s*[-*•]\s+|^\s*\d+[.)]\s+)", re.M)


def clean_for_speech(text: str) -> str:
    """Strip markdown, zero-width glitches, model tags, and meta-narration."""
    t = unicodedata.normalize("NFKC", text or "")
    t = _ZERO_WIDTH_CHARS.sub("", t)
    t = _NARROW_SPACES.sub(" ", t)
    t = re.sub(r"</?[a-zA-Z_]+[^>]*>", "", t)
    t = _STAGE_PARENS.sub(" ", t)
    t = _STAGE_BRACKETS.sub(" ", t)
    t = _META_WAIT_LINE.sub(" ", t)
    t = _BROKEN_PAREN_STUTTER.sub(" ", t)
    t = _ROLE_SWITCH_LEAK.sub("", t)
    t = _ROLE_PREFIX.sub("", t)
    t = _DOUBLE_TITLE.sub(r"\1.", t)
    t = _ELLIPSIS_RUN.sub(". ", t)
    t = _MARKUP.sub("", t)
    t = re.sub(r"\s+([,.!?])", r"\1", t)
    return re.sub(r"[ \t\r\n]+", " ", t).strip()


_INTERNAL_OPEN = re.compile(r"<(think|thinking|reflection|scratchpad|system|tool|function)\b[^>]*>", re.I)


class SentenceSplitter:
    """Feed streamed text; get back whole sentences as soon as they end.

    Text inside internal tags (<thinking>…</thinking> and similar) is never returned: a model
    that leaks its reasoning into the reply must not have it read out to the caller.
    """

    def __init__(self) -> None:
        self.buf = ""
        self.hidden = ""  # an internal span still waiting for its closing tag
        self.dropped = 0  # characters of internal text dropped (logged by the caller)

    def _hide_internal(self) -> None:
        while True:
            if self.hidden:  # inside an internal span: wait for its closing tag
                tag = _INTERNAL_OPEN.match(self.hidden).group(1)
                close = re.search(rf"</{tag}\s*>", self.hidden, re.I)
                if close is None:
                    return
                self.dropped += close.end()
                self.buf += " " + self.hidden[close.end():]
                self.hidden = ""
            m = _INTERNAL_OPEN.search(self.buf)
            if m is None:
                return
            self.buf, self.hidden = self.buf[:m.start()], self.buf[m.start():]

    def feed(self, chunk: str) -> list[str]:
        if self.hidden:
            self.hidden += chunk
        else:
            self.buf += chunk
        self._hide_internal()
        out: list[str] = []
        start = 0
        for m in _END.finditer(self.buf):
            piece = self.buf[start:m.end()]
            stripped = piece.rstrip()
            # "Dr. Rao", "U.S.", "10.30", and "a.m." are not sentence ends
            if m.group(0).startswith(".") and (
                _ABBREV.search(stripped)
                or (re.search(r"\d\.$", stripped) and re.match(r"\s*\d", self.buf[m.end():]))
            ):
                continue
            s = clean_for_speech(piece)
            if s:
                out.append(s)
            start = m.end()
        self.buf = self.buf[start:]
        return out

    def flush(self) -> list[str]:
        if self.hidden:  # never closed: drop it
            self.dropped += len(self.hidden)
            self.hidden = ""
        s = clean_for_speech(self.buf)
        self.buf = ""
        return [s] if s else []


def _sentence_sig(sentence: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", sentence.lower())
    return set(words)


def _is_repetitive(candidate: str, seen: list[str]) -> bool:
    norm = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
    if not norm:
        return True
    cand_words = norm.split()
    cand_set = set(cand_words)
    for prev in seen:
        prev_norm = re.sub(r"[^a-z0-9]+", " ", prev.lower()).strip()
        if norm == prev_norm:
            return True
        prev_words = prev_norm.split()
        # Catch restarted enumerations ("We have Dr. Meera Kulkarni ...")
        if len(cand_words) >= 5 and len(prev_words) >= 5 and cand_words[:4] == prev_words[:4]:
            return True
        if len(cand_set) >= 5:
            prev_set = set(prev_words)
            overlap = len(cand_set & prev_set) / max(1, min(len(cand_set), len(prev_set)))
            if overlap >= 0.85 and len(cand_set & prev_set) >= 5:
                return True
    return False


@dataclass
class TurnSpeechGuard:
    """Streaming L3 reply + anti-hallucination shield for one assistant turn."""

    lang: str = "en"
    max_sentences: int = 4
    max_chars: int = 560
    splitter: SentenceSplitter = field(default_factory=SentenceSplitter)
    emitted: list[str] = field(default_factory=list)
    replaced_categories: set[str] = field(default_factory=set)
    chars_emitted: int = 0
    aborted: bool = False
    _raw_tail: str = ""

    def _filter_sentences(self, raw_sentences: list[str]) -> tuple[list[str], str | None, list[str]]:
        safe: list[str] = []
        violations: list[str] = []
        abort_reason: str | None = None
        for sent in raw_sentences:
            # Drop fragment remnants shorter than 2 alphanumeric characters.
            if not re.search(r"[A-Za-z0-9\u0900-\u097F\u0C80-\u0CFF]{2,}", sent):
                continue
            if len(self.emitted) >= self.max_sentences or (
                self.chars_emitted > 0 and self.chars_emitted + len(sent) > self.max_chars
            ):
                abort_reason = "budget_exceeded"
                break
            if _is_repetitive(sent, self.emitted):
                abort_reason = "duplicate_loop"
                break
            res = check_sentence(sent, self.lang)
            if not res.ok and res.category:
                violations.append(res.category)
                if res.category in self.replaced_categories:
                    continue
                self.replaced_categories.add(res.category)
                sent = res.text
            self.emitted.append(sent)
            self.chars_emitted += len(sent)
            safe.append(sent)
        return safe, abort_reason, violations

    def feed(self, chunk: str) -> GuardStep:
        if self.aborted or not chunk:
            return GuardStep([], abort_stream=self.aborted)
        self._raw_tail = (self._raw_tail + chunk)[-160:]
        if _DEGENERATION_BURST.search(self._raw_tail) or _ROLE_SWITCH_LEAK.search(chunk):
            # Keep any complete valid sentences before the burst, drop corrupted partial tail.
            clean_part = _DEGENERATION_BURST.split(chunk, 1)[0]
            clean_part = _ROLE_SWITCH_LEAK.split(clean_part, 1)[0]
            sentences = self.splitter.feed(clean_part + " ") if clean_part else []
            self.splitter.buf = ""
            self.splitter.hidden = ""
            safe, _, violations = self._filter_sentences(sentences)
            self.aborted = True
            return GuardStep(safe, abort_stream=True, reason="degeneration_burst", violations=tuple(violations))

        sentences = self.splitter.feed(chunk)
        safe, abort_reason, violations = self._filter_sentences(sentences)
        if abort_reason:
            self.aborted = True
            return GuardStep(safe, abort_stream=True, reason=abort_reason, violations=tuple(violations))
        return GuardStep(safe, abort_stream=False, violations=tuple(violations))

    def flush(self) -> GuardStep:
        if self.aborted:
            return GuardStep([], abort_stream=True)
        sentences = self.splitter.flush()
        safe, abort_reason, violations = self._filter_sentences(sentences)
        if abort_reason:
            self.aborted = True
        return GuardStep(safe, abort_stream=self.aborted, reason=abort_reason, violations=tuple(violations))
