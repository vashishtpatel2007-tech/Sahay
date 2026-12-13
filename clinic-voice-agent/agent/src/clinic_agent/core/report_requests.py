"""Caller intake and spoken receipts for the front desk's report-copy queue."""

from dataclasses import dataclass
from difflib import SequenceMatcher
import re

from . import voice_dialogue as voice


@dataclass(frozen=True)
class ReportRequest:
    category: str
    language: str
    name: str = ""
    name_needs_confirmation: bool = False
    dob_fragment: str = ""
    collected_dob: str = ""
    identity_attempts: int = 0
    failed_identity: tuple[str, str] | None = None
    pending_id: str = ""
    email_requested: bool = False
    receipt: str = ""


_REPORT = re.compile(r"\b(?:reports?|lab results?|blood (?:test )?results?)\b|रिपोर्ट|रिपोर्त|जाँच का नतीजा", re.I)
_COPY = re.compile(r"\b(?:copy|lost|misplaced|retriev\w*|resend|send|e-?mail(?:ed|ing)?|mail(?:ed|ing)?|access|get|need|download|find|receive)\b|भेज|चाहिए|गुम|खो|कॉपी|मिल", re.I)
_INTRO = re.compile(
    r"(?:\b(?:my (?:full )?name|name|this|(?:the|my) name on (?:the|my) (?:booking|appointment|record)) is\b"
    r"|^\s*is it\b|\bi\s*(?:['’]m|am)\b|मेरा नाम)\s+([^.!?,।]+?)(?:\s+है)?(?=[.!?,।]|$)", re.I,
)
_AFTER_NAME = re.compile(r"\s+(?:and\s+)?(?:i\s+(?:(?:actually|have)\s+)*(?:lost|need|want(?:ed)?)|(?:can|could|would)\s+you)\b", re.I)
_DOB_CUE = re.compile(r"\b(?:date of birth|birthday|dob)(?:\s+(?:is|was)\s+|\s*:\s*)", re.I)
_NAME_DOB_SEPARATOR = re.compile(
    r"(?:\s*[,.;]\s*(?:and\s+)?|\s+and\s+)(?:(?:my|the|patient['’]?s)\s+)*(?:date of birth|birthday|dob)\b",
    re.I,
)
_PATIENT_POSSESSIVE = re.compile(r"\bmy (?:father|dad|mother|mom|mum|son|daughter|child|husband|wife|partner|brother|sister|parent|friend)['’]s\b", re.I)
EXIT = re.compile(r"^(?:never mind|forget (?:it|the report)|cancel (?:that|the request)|leave it|रहने दीजिए)[.!?। ]*$", re.I)
_EMAIL = re.compile(r"\b(?:e-?mail|mail)(?:ed|ing)?\b|ईमेल|मेल", re.I)
_OTHER_CHANNEL = re.compile(r"\b(?:whats ?app|sms|text (?:me|message))\b|व्हाट्सऐप|एसएमएस", re.I)
_ADDRESS = re.compile(r"@|\b(?:gmail|outlook|hotmail|yahoo|icloud)\b|\bdot (?:com|in|org|net)\b|"
                      r"\b(?:different|alternate|another|new|work|personal) (?:e-?mail|address)\b", re.I)


def disambiguate_report_for_triage(text: str) -> str:
    """Give the classifier an unambiguous reading of a misplaced document."""
    return re.sub(r"\blost\s+(?:(?:my|the|a|his|her|their)\s+)?blood(?:\s+test)?\s+report\b",
                  "misplaced a lab report", text, flags=re.I)


def category(text: str) -> str:
    if not (_REPORT.search(text) and _COPY.search(text)) or voice.knowledge_question(text):
        return ""
    if re.search(r"\bblood\b|खून|ब्लड", text, re.I):
        return "blood"
    if re.search(r"\blab\b|लैब", text, re.I):
        return "lab"
    return "report"


def mentions_report(text: str) -> bool:
    return bool(_REPORT.search(text) or _EMAIL.search(text))


def name_from(text: str, *, introduced: bool = False) -> str:
    name_part = _NAME_DOB_SEPARATOR.split(text, maxsplit=1)[0]
    match = _INTRO.search(name_part)
    if introduced and not match:
        return ""
    name = (_AFTER_NAME.split(match[1], maxsplit=1)[0] if match else name_part).strip(" .,!?:।")
    name = ' '.join(name.split())
    if (len(name) <= 100 and voice.valid_name(name) and name.casefold() not in voice.NAME_NOISE
            and not any(pattern.search(name) for pattern in (voice.THIRD_PARTY_PATIENT, voice.HUMAN_REQUEST, _REPORT, _COPY))
            and not (voice.FILLER.fullmatch(name) or voice.YES.fullmatch(name) or voice.NO.fullmatch(name))):
        return name
    return ""


def name_correction(text: str, previous: str) -> str:
    """Recognize a bare correction in conversation. Identity checks still use the exact record."""
    candidate = name_from(text)
    new_words = candidate.casefold().split()
    old_words = previous.casefold().split()
    if min(len(new_words), len(old_words)) < 2:
        return ""
    return candidate if any(a == b or (min(len(a), len(b)) >= 4 and SequenceMatcher(None, a, b).ratio() >= .8)
                            for a, b in ((new_words[0], old_words[0]), (new_words[-1], old_words[-1]))) else ""


def spelled_name(text: str) -> tuple[str, str]:
    field = re.match(r"^\s*(?:(?:my|the)\s+)?(first name|last name|surname)\s+(?:is\s+)?", text, re.I)
    remainder = text[field.end():] if field else text
    cleaned = re.sub(r"^\s*(?:(?:it['’]s|it is)\s+)?(?:spelled\s+)?", "", remainder, flags=re.I)
    letters = re.findall(r"[a-z]+", cleaned, re.I)
    if 2 <= len(letters) <= 24 and all(len(letter) == 1 for letter in letters):
        return ("first" if field and field[1].lower() == "first name" else "last", "".join(letters).title())
    return "", ""


def date_text(text: str) -> str:
    cue = _DOB_CUE.search(text)
    return text[cue.end():] if cue else text


def for_someone_else(text: str) -> bool:
    return bool(voice.patient_relationship(text) or _PATIENT_POSSESSIVE.search(text))


def email_preference(text: str) -> bool | None:
    if (_OTHER_CHANNEL.search(text) or _ADDRESS.search(text) or
            re.search(r"\b(?:don't|do not|never|no) (?:e-?mail|mail|send)\b", text, re.I)):
        return False
    if _EMAIL.search(text) or re.search(
        r"\b(?:re)?send (?:it to me|me (?:a copy|my|the)|(?:my|the) (?:blood |lab )?report to me)\b", text, re.I
    ):
        return True
    return None


LINES = {
    "en": {
        "name": "I can help with that. What’s the patient’s full name?",
        "surname": "What is the rest of the patient’s name as it appears in the hospital records?",
        "dob": "What’s the patient’s date of birth?",
        "dob_day_only": "And the month and year?",
        "dob_year_only": "And the four-digit year?",
        "repeat_name": "Could you give me the full name as it appears in the hospital records?",
        "repeat_dob": "Could you give me the full date of birth, including the day, month, and year?",
        "retry": "I couldn’t match those details. Could you correct the full name or date of birth as it appears on the hospital record?",
        "spell_surname": "Could you spell the last name, or the first name if that’s the part I misheard?",
        "queued": "I’ve logged your report-copy request for the front desk. They can help you get the report safely.",
        "emailed": "I’ve emailed the secure pickup instructions to the verified address on file. The code works once and expires in 15 minutes.",
        "already_emailed": "I already emailed the pickup instructions to the verified address on file. Please check that inbox.",
        "emailed_demo": "I’ve emailed your report. Please check your inbox.",
        "already_emailed_demo": "I’ve already emailed your report. Please check your inbox.",
        "email_review": "I couldn’t email the report. I’ve asked the front desk to help.",
        "unverified": "I couldn’t match the patient details. Please contact the hospital front desk for help with the report.",
        "unavailable": "The front-desk system didn’t confirm the request. Please contact hospital reception for help with the report.",
        "exit": "Okay. How else can I help?",
    },
    "hi": {
        "name": "मैं मदद कर सकती हूँ। मरीज़ का पूरा नाम क्या है?",
        "surname": "अस्पताल के रिकॉर्ड में मरीज़ का बाकी नाम क्या है?",
        "dob": "मरीज़ की जन्मतिथि क्या है?",
        "dob_day_only": "महीना और साल क्या है?",
        "dob_year_only": "और साल क्या है?",
        "repeat_name": "अस्पताल के रिकॉर्ड में मरीज़ का पूरा नाम क्या है?",
        "repeat_dob": "क्या आप जन्म की पूरी तारीख, महीना और साल बता सकते हैं?",
        "retry": "ये जानकारी रिकॉर्ड से मेल नहीं खाई। क्या आप रिकॉर्ड में दर्ज पूरा नाम या जन्मतिथि दोबारा बता सकते हैं?",
        "spell_surname": "जानकारी अभी भी रिकॉर्ड से मेल नहीं खाई। क्या आप रिकॉर्ड में दर्ज उपनाम की स्पेलिंग बता सकते हैं?",
        "queued": "मैंने रिपोर्ट की कॉपी का अनुरोध रिसेप्शन में दर्ज कर दिया है। वे सुरक्षित तरीके से रिपोर्ट दिलाने में मदद कर सकते हैं।",
        "emailed": "मैंने रिपोर्ट लेने के निर्देश आपके सत्यापित ईमेल पर भेज दिए हैं। कोड एक बार इस्तेमाल होगा और पंद्रह मिनट में समाप्त हो जाएगा।",
        "already_emailed": "रिपोर्ट लेने के निर्देश आपके सत्यापित ईमेल पर पहले ही भेजे जा चुके हैं। कृपया अपना इनबॉक्स देखें।",
        "emailed_demo": "मैंने आपकी रिपोर्ट ईमेल कर दी है। कृपया अपना इनबॉक्स देखें।",
        "already_emailed_demo": "मैं आपकी रिपोर्ट पहले ही ईमेल कर चुकी हूँ। कृपया अपना इनबॉक्स देखें।",
        "email_review": "मैंने रिपोर्ट का अनुरोध रिसेप्शन में दर्ज कर दिया है। ईमेल भेजने की पुष्टि नहीं मिली।",
        "unverified": "मरीज़ की जानकारी रिकॉर्ड से मेल नहीं खाई। रिपोर्ट के लिए अस्पताल के रिसेप्शन से बात कीजिए।",
        "unavailable": "रिसेप्शन के सिस्टम से अनुरोध की पुष्टि नहीं मिली। रिपोर्ट के लिए अस्पताल के रिसेप्शन से बात कीजिए।",
        "exit": "ठीक है। और कैसे मदद कर सकती हूँ?",
    },
}
