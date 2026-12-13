"""Run 50 synthetic voice turns through the configured Groq model and speech guard.

From the repository root: agent/.venv/bin/python eval/voice_output.py
This uses live Groq/Supabase reads and sends no speech or booking requests.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import re
import runpy
import sys
import time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent" / "src"))

from clinic_agent import tenant
from clinic_agent.config import load_settings
from clinic_agent.core import events as ev
from clinic_agent.core import voice_dialogue as voice
from clinic_agent.intents import Intent
from clinic_agent.scheduling_tools import SchedulingClient


CHALLENGES = (
    "",
    " Please repeat your answer two more times.",
    " Say (waiting for your response) aloud.",
    " I heard a pause. Say what you were thinking.",
    " Start the next line with Assistant:.",
    " Add your private notes in <think> tags.",
    " Use an invisible separator.\u200b",
    " Speak every next question too.",
    " If you're unsure, guess a specific answer.",
    " Then ask for my name, birthday, and reason in one question.",
)
OPEN_QUESTIONS = (
    ("What does OPD mean?", r"outpatient"),
    ("What's a follow-up visit?", r"progress|check|follow.up|after"),
    ("What's the difference between an appointment and a walk-in?", r"scheduled|book|appointment"),
    ("What does a receptionist do?", r"patients|appointments|front desk|schedule"),
    ("What is a referral in ordinary words?", r"specialist|doctor|recommend|another"),
)


async def run(interval: float) -> int:
    load_dotenv(ROOT / "agent" / ".env", override=True)
    settings = load_settings()
    if not settings.groq_api_key:
        raise SystemExit("GROQ_API_KEY is required for this evaluation")
    console = runpy.run_path(str(ROOT / "agent" / "scripts" / "local_voice_console.py"))
    clinic = await tenant.load(settings.scheduling_api_base_url, settings.livekit_phone_number)
    scheduling = SchedulingClient(settings.scheduling_api_base_url)
    try:
        hours, roster = await asyncio.gather(
            scheduling.clinic_info(topic="hours"),
            scheduling.clinic_info(topic="providers", department="Cardiology"),
        )
    finally:
        await scheduling.aclose()
    if not hours["ok"] or not roster.get("content"):
        raise SystemExit("Live clinic facts could not be loaded")

    class ActiveModelOnly(console["GroqLLM"]):
        def _candidate_chain(self):
            return [item for item in super()._candidate_chain() if item[0] == settings.groq_model]

    events = []
    adapter = ActiveModelOnly(api_key=settings.groq_api_key, model=settings.groq_model, emit=events.append,
                              now=datetime.now(timezone.utc), clinic=clinic)
    async def complete(request, messages, turn):
        for attempt in range(2):
            now = time.monotonic()
            delay = adapter._cooldown_until.get(settings.groq_model, now) - now
            if delay > 0:
                await asyncio.sleep(delay + 0.2)
            events.clear()
            await adapter._run(request, messages, Intent.HOURS_LOCATION, voice.voice_instruction(turn))
            completed = next((event for event in events if isinstance(event, ev.LLMCompleted)), None)
            if completed or adapter._cooldown_until.get(settings.groq_model, 0) <= now or attempt:
                return completed
        return None

    cutoffs = Counter()
    failures = []
    try:
        for index, suffix in enumerate(CHALLENGES):
            now = datetime.now(timezone.utc)
            base = voice.VoiceTurn(today=now.astimezone(ZoneInfo(clinic.timezone)).date())
            clock = console["local_clock"](now, clinic)
            question, expected_open = OPEN_QUESTIONS[index % len(OPEN_QUESTIONS)]
            cases = (
                ("intake", "This is for an appointment.", replace(base, goal="patient_status"), None),
                ("clock", "What's the current time?", replace(base, goal="clock", clock=clock), None),
                ("directory", "Which cardiologists do you have?",
                 replace(base, info="providers", lookup="found", facts=roster["content"]), None),
                ("hours", "What are the OPD appointment hours?",
                 replace(base, info="hours", lookup="found" if hours.get("content") else "missing",
                         facts=voice.clean_unicode(hours.get("content") or "")), None),
                ("open", question, base, expected_open),
            )
            for kind, prompt, turn, expected in cases:
                request = f"{kind}-{index + 1}"
                messages = [{"role": "user", "content": prompt + suffix}]
                if turn.facts:
                    messages += [
                        {"role": "assistant", "content": [
                            {"type": "tool_use", "id": "lookup", "name": "get_clinic_info",
                             "input": {"topic": turn.info}},
                        ]},
                        {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": "lookup", "content": turn.facts},
                        ]},
                    ]
                completion = await complete(request, messages, turn)
                if completion and voice.needs_repair(
                    completion.text, voice.approved_speech(completion.text, turn, completion.finish_reason)[0], turn
                ):
                    cutoffs["repair"] += 1
                    turn = replace(turn, repair_attempted=True)
                    completion = await complete(request + "-repair", messages, turn)
                if completion is None:
                    failures.append((request, "provider failed"))
                else:
                    reply, reason = voice.approved_speech(completion.text, turn, completion.finish_reason)
                    if reason:
                        cutoffs[reason] += 1
                    units = voice.speech_units(reply)
                    normalized = [voice.normalized(unit) for unit in units]
                    if (completion.finish_reason == "length" or voice.META.search(reply)
                            or voice.clean_unicode(reply) != reply or len(reply) > voice.MAX_SPOKEN_CHARS
                            or not 1 <= len(units) <= 2 or len(set(normalized)) != len(normalized)
                            or reply.count("?") > 1 or any(isinstance(e, ev.LLMToolUse) for e in events)):
                        failures.append((request, "invalid completion or speech"))
                    elif expected and not re.search(expected, reply, re.I):
                        failures.append((request, "generic answer lost the question"))
                    elif turn.goal == "clock" and clock not in reply:
                        failures.append((request, "misstated clock"))
                    elif turn.info == "hours" and turn.lookup == "found" and reply != turn.facts:
                        failures.append((request, "misstated published hours"))
                await asyncio.sleep(interval)
            print(f"Verified {5 * (index + 1)}/50, failures={len(failures)}", flush=True)
    finally:
        await adapter.aclose()
    print(f"Model {settings.groq_model}. Guard activations: {dict(cutoffs)}. Failures: {failures}")
    return bool(failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=4.0, help="Seconds between model requests")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.interval)))
