"""Keep short-lived routing evidence from completed turns in a single call."""

import re
from typing import Literal
from collections import deque
from dataclasses import dataclass

from .lexicon import normalise


_SYMPTOMS = re.compile(
    r"\b(?:dizz(?:y|iness)|lightheaded|faint(?:ing)?|weak(?:ness)?|pain|hurts?|aching|ache|nausea|nauseous|"
    r"vomit(?:ing)?|breath(?:ing|less)|fever|bleed(?:ing)?|swelling|numb(?:ness)?|"
    r"chakkar|kamzori|dard|ghabrahat|bukhar|ultee|ulti|sujan)\b|चक्कर|कमज़ोरी|कमजोरी|दर्द|घबराहट|बुखार|"
    r"ತಲೆ ತಿರುಗು|ನೋವು|ದೌರ್ಬಲ್ಯ|ಜ್ವರ"
)
_WORSENING = re.compile(
    r"\b(?:getting worse|got worse|much worse|worse now|more dizzy|more pain|more unwell|"
    r"more severe|worsening|spreading|can'?t manage|cannot manage|unbearable|can'?t bear|"
    r"very urgent|really urgent|extremely urgent|super urgent|it'?s urgent|need(?:s)? urgent|"
    r"badhta ja raha|badh gaya|aur zyada|zyada ho raha|kam nahi ho raha|bahut urgent)\b|"
    r"बढ़ रहा|बढ़ गया|और ज़्यादा|और ज्यादा|बहुत अर्जेंट|ಹೆಚ್ಚಾಗುತ್ತಿದೆ|ಇನ್ನೂ ಕೆಟ್ಟ"
)
_NEEDS_HELP = re.compile(
    r"\b(?:need help|help me|please help|need someone|madad chahiye|madad karo|madad kijiye)\b|"
    r"मदद चाहिए|मेरी मदद|ಸಹಾಯ ಬೇಕು|ಸಹಾಯ ಮಾಡಿ"
)
_ADMIN = re.compile(
    r"\b(?:slot|reschedul\w*|insurance|bill(?:ing)?|directions|parking|waiting time|timings?|hours?|"
    r"help (?:me )?(?:book|pay|find|reschedule|cancel)|help with (?:my |the )?appointment)\b|"
    r"बुकिंग|बिलिंग|ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ಬುಕ್"
)
_EXCLUSION = re.compile(
    r"\b(?:no longer|no (?:more |signs? of )?(?:pain|dizziness|weakness|fever|bleeding)|never had|"
    r"not (?:in pain|dizzy|getting worse|worse|having|feeling)|is not getting worse|"
    r"feel better|feeling better|improving|hypothetical|what if|if i|used to|last year)\b|"
    r"अब ठीक|अब दर्द नहीं|दर्द नहीं|ನೋವಿಲ್ಲ|ಈಗ ಚೆನ್ನಾಗಿದ್ದೇನೆ"
)


ConversationCue = Literal["reported_worsening", "repeated_help_after_symptom", "vocal_fear_with_symptoms"]


@dataclass(frozen=True)
class TurnCue:
    symptom: bool
    help_requested: bool


@dataclass(frozen=True)
class ConversationEvidence:
    reason: ConversationCue
    symptom_turns: int
    help_turns: int
    emotion_supported: bool


class ConversationSafety:
    def __init__(self, *, window: int = 5):
        self.recent: deque[TurnCue] = deque(maxlen=max(3, window))
        self.reported = False
        self.last_text = ""

    def observe(self, text: str, *, vocal_fear: bool = False) -> ConversationEvidence | None:
        norm = normalise(text)
        self.last_text = norm
        if self.reported or not norm:
            return None
        excluded = bool(_EXCLUSION.search(norm))
        symptom = not excluded and bool(_SYMPTOMS.search(norm))
        administrative = bool(_ADMIN.search(norm))
        help_requested = not excluded and not administrative and bool(_NEEDS_HELP.search(norm))
        symptom_turns = sum(turn.symptom for turn in self.recent)
        help_turns = sum(turn.help_requested for turn in self.recent)
        self.recent.append(TurnCue(symptom, help_requested))
        if excluded or (administrative and not symptom):
            return None
        if symptom_turns and _WORSENING.search(norm):
            reason: ConversationCue = "reported_worsening"
        elif symptom_turns and help_turns and help_requested:
            reason = "repeated_help_after_symptom"
        elif symptom_turns and (symptom or help_requested) and vocal_fear:
            reason = "vocal_fear_with_symptoms"
        else:
            return None
        self.reported = True
        return ConversationEvidence(reason, symptom_turns + symptom, help_turns + help_requested, vocal_fear)
