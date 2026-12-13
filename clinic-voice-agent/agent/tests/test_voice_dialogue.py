"""Regression coverage for guarded speech, caller pauses, and booking authorization."""

from datetime import date
from itertools import product

import pytest

from clinic_agent.core import events as ev
from clinic_agent.core.actions import InvokeTool, Speak, StartLLM, TransferToHuman
from clinic_agent.core.voice_dialogue import VoiceTurn, approved_speech
from test_reducer import Driver


def conversation(voice_date="2026-12-12"):
    driver = Driver()
    driver.send(ev.CallStarted(call_id="voice-regression", voice_date=voice_date))
    driver.send(ev.CallerPresent())
    driver.send(ev.BotStoppedSpeaking(utterance_id="utt-1"))
    return driver


def say(driver, text, *, clock=""):
    return driver.send(ev.FinalTranscript(text=text, local_time=clock))


def test_open_console_social_check_in_and_explicit_clock_question():
    driver = conversation("")
    greeting = driver.send(ev.FinalTranscript(text="Hey. How are doing?", local_time="2:59 AM IST"))
    speech = next(a for a in greeting if isinstance(a, Speak))
    assert speech.text == "Doing well, thanks for asking. How can I help?"
    assert not any(isinstance(a, StartLLM) for a in greeting)
    clock = driver.send(ev.FinalTranscript(text="What time is it?", local_time="2:59 AM IST"))
    assert next(a for a in clock if isinstance(a, Speak)).text == "It’s 2:59 AM IST."


def test_open_console_enters_guarded_booking_and_keeps_readback_conversational():
    driver = conversation("")
    driver.send(ev.FinalTranscript(text="Hey. I wanted to book an appointment.", local_date="2026-12-13"))
    assert driver.state.voice_turn.booking is not None
    generate(driver, "What name should I put on the appointment?")
    specialty, = say(driver, "I want to meet a cardiology doctor, the best one you have.")
    assert isinstance(specialty, Speak) and "cardiology" in specialty.text
    say(driver, "Synthetic Caller. I'm a new patient.")
    assert driver.state.voice_turn.goal == "dob"
    assert driver.state.voice_turn.booking.new_patient is True
    generate(driver, "Could you tell me your date of birth?")
    say(driver, "Nineteen June two thousand two.")
    assert driver.state.voice_turn.goal == "date"
    date_prompt = generate(driver, "Got it, June 19 2002. What day works for you?")
    assert date_prompt.text == "What day works for you?"
    check, = say(driver, "Tomorrow.")
    assert check.arguments == {"date":"2026-12-14", "department":"Cardiology"}
    complete(driver, check, count=1, slots=[{"slot_id":77, "provider_name":"Dr. Vikram Menon",
                                            "display_time":"Monday, December 14 at 9:30 AM", "specialty":"Cardiology"}])
    generate(driver, "Monday, December 14 at 9:30 AM with Dr. Vikram Menon. Would that work?")
    hold, = say(driver, "Nine thirty works.")
    complete(driver, hold, hold_id="stable-hold")
    speech = generate(driver, "Name: Synthetic Caller. Date of birth: 06/19/2002. Monday, December 14 at 9:30 AM with Dr. Vikram Menon. Shall I confirm it?")
    assert "06/19/2002" not in speech.text and "name:" not in speech.text.lower()
    assert "Vikram Menon" in speech.text and "9:30" in speech.text
    confirm, = say(driver, "Yes. Please confirm.")
    assert confirm.name == "confirm_booking" and confirm.arguments["hold_id"] == "stable-hold"


@pytest.mark.parametrize("mode", ["", "2026-12-12"])
def test_lost_report_uses_a_real_staff_request_in_both_voice_modes(mode):
    driver = conversation(mode)
    say(driver, "Hey. I'm Kabeer Shah.")
    actions = say(driver, "I lost my blood report and want to retrieve it. Can you send it to me?")
    speech = next(action for action in actions if isinstance(action, Speak))
    assert "date of birth" in speech.text and not any(isinstance(a, StartLLM) for a in actions)
    assert say(driver, "Uh.") == []
    tool = next(action for action in say(driver, "21 April 1988") if isinstance(action, InvokeTool))
    assert tool.name == "request_report_copy"
    assert tool.arguments == {"name": "Kabeer Shah", "date_of_birth": "04/21/1988", "category": "blood", "email_requested": True}
    assert "04/21/1988" not in str(driver.state.messages)
    assert say(driver, "Thank you") == []
    correction, = driver.send(ev.ToolCompleted(tool_call_id=tool.tool_call_id, name=tool.name, http_status=403))
    assert "couldn’t match" in correction.text
    retried = next(action for action in say(driver, "Kabir Shah") if isinstance(action, InvokeTool))
    assert retried.arguments["date_of_birth"] == "04/21/1988"
    done, = driver.send(ev.ToolCompleted(tool_call_id=retried.tool_call_id, name=retried.name, ok=True,
                                       result={"status": "queued", "reference": "RR-DEMO"}))
    assert "logged" in done.text and "portal" not in done.text and "sent" not in done.text
    assert driver.state.report_request.receipt == "queued"


def test_report_outage_does_not_claim_success():
    driver = conversation("")
    ask_name, = say(driver, "Can you resend my lab results?")
    assert "full name" in ask_name.text
    say(driver, "Asha Rao")
    tool = next(action for action in say(driver, "15 December 1972") if isinstance(action, InvokeTool))
    reply, = driver.send(ev.ToolCompleted(tool_call_id=tool.tool_call_id, name=tool.name, http_status=503))
    assert "didn’t confirm" in reply.text and "logged" not in reply.text


def test_lost_report_spoken_dob_can_be_corrected_without_repeating_name():
    driver = conversation("")
    say(driver, "I wanted my blood report, actually. I have lost it.")
    say(driver, "Kabir Shah.")
    first = next(a for a in say(driver, "Twenty four zero four nineteen eighty eight.") if isinstance(a, InvokeTool))
    assert first.arguments["date_of_birth"] == "04/24/1988"
    driver.send(ev.ToolCompleted(tool_call_id=first.tool_call_id, name=first.name, http_status=403))
    second = next(a for a in say(driver, "Twenty first April nineteen eighty eight.") if isinstance(a, InvokeTool))
    assert second.arguments == {"name":"Kabir Shah", "date_of_birth":"04/21/1988", "category":"blood", "email_requested":True}


@pytest.mark.parametrize("continuation", ["April nineteen eighty eight.", "The date is twenty first April nineteen eighty eight."])
def test_report_intake_recovers_after_misheard_name_and_split_date(continuation):
    driver = conversation("")
    say(driver, "Hey. I have actually lost my blood report, and I wanted it.")
    confirm = next(a for a in say(driver, "Kabisha.") if isinstance(a, Speak))
    assert "rest of the patient’s name" in confirm.text
    correction = next(a for a in say(driver, "My name is Kabir Shah.") if isinstance(a, Speak))
    assert "date of birth" in correction.text
    assert "month and year" in next(a for a in say(driver, "Twenty first") if isinstance(a, Speak)).text
    if continuation.startswith("The date"):
        assert not any(isinstance(a, (InvokeTool, StartLLM)) for a in
                       say(driver, "April nineteen twenty first April nineteen eighty eight."))
    tool = next(a for a in say(driver, continuation) if isinstance(a, InvokeTool))
    assert tool.arguments == {"name":"Kabir Shah", "date_of_birth":"04/21/1988", "category":"blood", "email_requested":True}


def test_passive_emailed_phrase_starts_report_intake():
    actions = say(conversation(""), "No. I wanted my blood report to be emailed. Can you do that?")
    assert any(isinstance(a, Speak) and "full name" in a.text for a in actions)
    assert not any(isinstance(a, StartLLM) for a in actions)


def test_first_name_and_dob_before_surname_do_not_trigger_lookup_early():
    driver = conversation("")
    say(driver, "I lost my blood report. Can you send it to me via email?")
    ask_surname = next(a for a in say(driver, "Lakshmi") if isinstance(a, Speak))
    assert "rest of the patient’s name" in ask_surname.text
    for utterance in ["fourteenth September nineteen fifty seven", "Fourteenth of September nineteen fifty seven"]:
        assert not any(isinstance(a, (InvokeTool, StartLLM)) for a in say(driver, utterance))
    tool = next(a for a in say(driver, "Hegde") if isinstance(a, InvokeTool))
    assert tool.arguments == {"name":"Lakshmi Hegde", "date_of_birth":"09/14/1957", "category":"blood", "email_requested":True}


def test_full_name_and_date_can_be_supplied_together():
    driver = conversation("")
    say(driver, "I lost my report.")
    say(driver, "Lakshmi")
    tool = next(a for a in say(driver, "My full name is Lakshmi Hegde, and my date of birth is fourteenth of September nineteen fifty seven.")
                if isinstance(a, InvokeTool))
    assert tool.arguments["name"] == "Lakshmi Hegde"
    assert tool.arguments["date_of_birth"] == "09/14/1957"


@pytest.mark.parametrize("success", [True, False])
def test_finished_report_does_not_start_booking_or_send_again_on_late_fragments(success):
    driver = conversation("")
    say(driver, "I wanted my blood report emailed.")
    say(driver, "Kabir Shah")
    tool = next(a for a in say(driver, "21 April 1988") if isinstance(a, InvokeTool))
    if not success:
        driver.send(ev.ToolCompleted(tool_call_id=tool.tool_call_id, name=tool.name, http_status=403))
        retry = say(driver, "21 April 1988")
        assert not any(isinstance(a, InvokeTool) for a in retry)
        assert "spell the last name" in next(a.text for a in retry if isinstance(a, Speak))
        tool = next(a for a in say(driver, "Kabir Shaw") if isinstance(a, InvokeTool))
    driver.send(ev.ToolCompleted(tool_call_id=tool.tool_call_id, name=tool.name, ok=success, http_status=200 if success else 403,
                                 result={"status":"queued", "reference":"RR-DEMO", "email_status":"attachment_accepted"} if success else {}))
    for fragment in ["Twenty first April nineteen eighty eight", "Kabir Shah"]:
        assert say(driver, fragment) == []
    actions = say(driver, "Can you email my report again?")
    repeated, = (a for a in actions if isinstance(a, Speak))
    assert not any(isinstance(a, (InvokeTool, StartLLM)) for a in actions)
    assert ("already emailed" in repeated.text) is success
    assert any(isinstance(a, StartLLM) for a in say(driver, "I'd like to book an appointment."))


def test_report_recovers_when_both_date_and_surname_need_correction():
    driver = conversation("")
    say(driver, "Hey. This is Lakshmi Hagide. I actually lost my blood report.")
    assert driver.state.report_request.name == "Lakshmi Hagide"
    say(driver, "Is it Lakshmi Hegede?")
    first = next(a for a in say(driver, "Twenty first September nineteen fifty seven.") if isinstance(a, InvokeTool))
    assert first.arguments["name"] == "Lakshmi Hegede"
    driver.send(ev.ToolCompleted(tool_call_id=first.tool_call_id, name=first.name, http_status=403))
    second = next(a for a in say(driver, "Fourteenth of September nineteen fifty seven.") if isinstance(a, InvokeTool))
    assert second.arguments["date_of_birth"] == "09/14/1957"
    correction, = driver.send(ev.ToolCompleted(tool_call_id=second.tool_call_id, name=second.name, http_status=403))
    assert "spell the last name" in correction.text
    third = next(a for a in say(driver, "H E G D E") if isinstance(a, InvokeTool))
    assert third.arguments == {"name":"Lakshmi Hegde", "date_of_birth":"09/14/1957", "category":"blood", "email_requested":True}


@pytest.mark.parametrize("birthday", ["April twenty first nineteen eighty eight", "Twenty first April 19 88"])
def test_report_resend_accepts_combined_name_and_spoken_birth_date(birthday):
    driver = conversation("")
    say(driver, "Can you send me my report again?")
    verify = next(a for a in say(driver, f"Kabir Shah and date of birth is {birthday}") if isinstance(a, InvokeTool))
    assert verify.arguments == {"name":"Kabir Shah", "date_of_birth":"04/21/1988", "category":"report", "email_requested":True}


def test_repeating_birth_date_after_rejection_prompts_for_name_without_resubmitting():
    driver = conversation("")
    say(driver, "Can you send me my blood report again?")
    say(driver, "Kabear Shah")
    verify = next(a for a in say(driver, "21 April 1988") if isinstance(a, InvokeTool))
    driver.send(ev.ToolCompleted(tool_call_id=verify.tool_call_id, name=verify.name, http_status=403))
    assert not any(isinstance(a, InvokeTool) for a in say(driver, "April twenty first nineteen eighty eight"))
    corrected = next(a for a in say(driver, "First name is spelled K A B I R") if isinstance(a, InvokeTool))
    assert corrected.arguments["name"] == "Kabir Shah"
    assert corrected.arguments["date_of_birth"] == "04/21/1988"


def test_mixed_script_report_birth_date_asks_only_for_missing_year():
    driver = conversation("")
    say(driver, "I lost my blood report. Could you email it?")
    say(driver, "क़बीर शाह,")
    reply = next(action for action in say(driver, "ట్వంటీ ఫస్ట్ ಏಪ್ರಿಲ್ నైన్") if isinstance(action, Speak))
    assert "four-digit year" in reply.text
    tool = next(action for action in say(driver, "Nineteen eighty eight.") if isinstance(action, InvokeTool))
    assert tool.arguments["date_of_birth"] == "04/21/1988"
    assert tool.arguments["name"] == "क़बीर शाह"


def test_misplaced_report_wording_preserves_other_information_for_triage():
    from clinic_agent.core.report_requests import disambiguate_report_for_triage

    assert disambiguate_report_for_triage("I lost my blood report. I have chest pain.") == (
        "I misplaced a lab report. I have chest pain."
    )
    assert disambiguate_report_for_triage("I lost a lot of blood") == "I lost a lot of blood"


def test_typed_name_correction_keeps_numeric_birth_date_after_rejection():
    driver = conversation("")
    say(driver, "I lost my blood report")
    say(driver, "my name is laksmi hegede i lost blood report can you mail it over")
    assert driver.state.report_request.name == "laksmi hegede"
    say(driver, "lakshmi hedge")
    first = next(a for a in say(driver, "14/09/1957") if isinstance(a, InvokeTool))
    assert first.arguments["name"] == "lakshmi hedge"
    assert first.arguments["date_of_birth"] == "09/14/1957"
    correction, = driver.send(ev.ToolCompleted(tool_call_id=first.tool_call_id, name=first.name, http_status=403))
    assert "correct the full name or date of birth" in correction.text
    second = next(a for a in say(driver, "Lakshmi Hegde") if isinstance(a, InvokeTool))
    assert second.arguments == {"name":"Lakshmi Hegde", "date_of_birth":"09/14/1957", "category":"blood", "email_requested":True}


@pytest.mark.parametrize(("utterance", "email_status", "spoken"), [
    ("Email me my blood report", "accepted", "emailed the secure pickup"),
    ("Email me my blood report", "attachment_accepted", "emailed your report"),
    ("Email me my blood report", "review", "couldn’t email the report"),
    ("Send my blood report to new@example.com", None, "logged your report-copy request"),
])
def test_report_email_uses_verified_destination_and_confirmed_receipt(utterance, email_status, spoken):
    driver = conversation("")
    say(driver, utterance)
    say(driver, "Kabir Shah")
    tool = next(action for action in say(driver, "21 April 1988") if isinstance(action, InvokeTool))
    assert "new@example.com" not in str(tool.arguments)
    assert bool(tool.arguments.get("email_requested")) is (email_status is not None)
    reply, = driver.send(ev.ToolCompleted(tool_call_id=tool.tool_call_id, name=tool.name, ok=True,
                                       result={"status": "queued", "reference": "RR-TEST", "email_status": email_status}))
    assert spoken in reply.text


@pytest.mark.parametrize("mode", ["", "2026-12-12"])
@pytest.mark.parametrize("published", [True, False])
def test_approved_clinic_guidance_does_not_pass_through_open_conversation(mode, published):
    driver = conversation(mode)
    question = "What is your records pickup policy?"
    tool, = say(driver, question)
    assert isinstance(tool, InvokeTool) and tool.name == "get_clinic_info"
    assert tool.arguments == {"topic": "knowledge", "question": question, "language": "en-IN"}
    guidance = "Pick up demo records from reception."
    reply, = driver.send(ev.ToolCompleted(
        tool_call_id=tool.tool_call_id, name=tool.name, ok=True,
        result={"topic": "knowledge", "content": guidance, "source": {"code": "KB-TEST"} if published else None},
    ))
    assert isinstance(reply, Speak)
    assert (reply.text == guidance) == published
    if not published:
        assert "couldn't verify" in reply.text


@pytest.mark.parametrize("mode", ["", "2026-12-12"])
def test_hospital_data_answers_stay_out_of_later_model_context(mode):
    driver = conversation(mode)
    lookup, = say(driver, "Where is the family waiting room?")
    assert lookup.name == "get_clinic_info" and lookup.arguments["topic"] == "knowledge"
    fact = "The family waiting room is opposite the south information desk."
    spoken, = driver.send(ev.ToolCompleted(
        tool_call_id=lookup.tool_call_id, name=lookup.name, ok=True,
        result={"topic": "knowledge", "content": fact, "source": {"code": "DEMO-SOURCE"}},
    ))
    assert spoken.text == fact
    assert fact not in str(driver.state.messages)
    assert not driver.state.voice_turn or not driver.state.voice_turn.facts


def test_returning_follow_up_verifies_identity_and_reuses_it_for_booking():
    driver = conversation("")
    def typed(text):
        return driver.send(ev.FinalTranscript(text=text, local_date="2026-12-13"))

    asked = next(a for a in typed("Hi, I'm Kabir Shah. Can you check what follow-up the hospital has on file for me?") if isinstance(a, Speak))
    assert "date of birth" in asked.text
    check = next(a for a in typed("My date of birth is twenty first April nineteen eighty eight.") if isinstance(a, InvokeTool))
    assert check.name == "verify_identity"
    assert check.arguments == {"name": "Kabir Shah", "date_of_birth": "04/21/1988"}
    note = "The care team requested a dressing follow-up with General Medicine."
    reply, = driver.send(ev.ToolCompleted(
        tool_call_id=check.tool_call_id, name=check.name, ok=True,
        result={"name": "Kabir Shah", "follow_up_note": note},
    ))
    assert reply.text == note
    availability = next(a for a in typed("Please book that dressing follow-up with General Medicine tomorrow.") if isinstance(a, InvokeTool))
    assert availability.name == "check_availability"
    assert availability.arguments["department"] == "General Medicine"
    booking = driver.state.voice_turn.booking
    assert (booking.name, booking.dob, booking.new_patient, booking.reason) == (
        "Kabir Shah", "04/21/1988", False, "Dressing follow-up",
    )


def test_verified_booking_lookup_and_resend_use_same_confirmed_appointment():
    driver = conversation("")
    def typed(text):
        return driver.send(ev.FinalTranscript(text=text, local_date="2026-12-13"))

    first = typed("My name is Kabir Shah. When is my next booking?")
    assert any("date of birth" in action.text for action in first if isinstance(action, Speak))
    verify = next(a for a in typed("21 April 1988") if isinstance(a, InvokeTool))
    assert verify.name == "verify_identity"
    lookup, = driver.send(ev.ToolCompleted(tool_call_id=verify.tool_call_id, name=verify.name,
                                         ok=True, result={"name":"Kabir Shah"}))
    assert lookup.name == "list_appointments"

    booking = {"confirmation_id":"APT-CONFIRMED","provider_name":"Dr. Ananya Rao",
               "display_time":"Monday, December 14 at 10:10 AM","start_time":"2026-12-14T10:10:00+05:30"}
    answer, = driver.send(ev.ToolCompleted(tool_call_id=lookup.tool_call_id, name=lookup.name,
                                          ok=True, result={"appointments":[booking]}))
    assert answer.text == "Your next appointment is Monday, December 14 at 10:10 AM IST with Dr. Ananya Rao."
    check = next(a for a in typed("Can you send it again?") if isinstance(a, InvokeTool))
    assert check.name == "list_appointments"
    resend, = driver.send(ev.ToolCompleted(tool_call_id=check.tool_call_id, name=check.name, ok=True,
                                          result={"appointments":[{**booking,"confirmation_id":"APT-OTHER"},booking]}))
    assert resend.name == "resend_confirmation"
    assert resend.arguments["confirmation_id"] == booking["confirmation_id"]
    accepted, = driver.send(ev.ToolCompleted(tool_call_id=resend.tool_call_id, name=resend.name,
                                          ok=True, result={"status":"queued"}))
    assert "queued" in accepted.text and "verified email" in accepted.text


def test_voice_reschedule_requires_readback_then_a_successful_write():
    driver = conversation("")
    def utterance(text):
        return driver.send(ev.FinalTranscript(text=text, local_date="2026-12-13"))
    def tool(text):
        return next(a for a in utterance(text) if isinstance(a, InvokeTool))
    def result(call, **fields):
        return driver.send(ev.ToolCompleted(tool_call_id=call.tool_call_id, name=call.name, ok=True, result=fields))

    utterance("I actually want to know my upcoming follow-ups.")
    identity = tool("My name is Kabir Shah. And my date of birth is twenty first of April nineteen eighty eight.")
    current = {"confirmation_id":"APT-TEST","slot_id":202612141010,"provider_name":"Dr. Ananya Rao",
               "display_time":"Monday, December 14 at 9:30 AM","start_time":"2026-12-14T09:30:00+05:30"}
    first_read, = result(identity,name="Kabir Shah")
    result(first_read,appointments=[current])
    lookup = tool("Can I reschedule the slot?")
    assert lookup.name=="list_appointments"
    available, = result(lookup,appointments=[current])
    assert available.arguments=={"date":"2026-12-14","provider_id":101}
    new_slot = {"slot_id":202612141016,"provider_name":"Dr. Ananya Rao","display_time":"Monday, December 14 at 11:30 AM"}
    result(available,slots=[new_slot])
    readback = next(a for a in utterance("Eleven thirty would work the best.") if isinstance(a, Speak))
    assert "11:30 AM" in readback.text
    early = utterance("Yes.")
    assert not any(isinstance(a,InvokeTool) for a in early)
    repeated = next(a for a in early if isinstance(a,Speak))
    driver.send(ev.BotStartedSpeaking(utterance_id=repeated.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=repeated.utterance_id,completed=True))
    move=tool("Yes. Please confirm.")
    assert move.name=="reschedule_appointment" and move.arguments["new_slot_id"]==new_slot["slot_id"]
    response, = result(move,confirmation_id="APT-TEST",display_time=new_slot["display_time"],provider_name=new_slot["provider_name"])
    assert "I moved" in response.text and "11:30 AM" in response.text


def test_new_booking_drops_name_introduction_from_the_saved_name():
    driver = conversation("2026-12-13")
    say(driver, "I’d like to book an appointment.")
    say(driver, "Name is Aman Patel.")
    assert driver.state.voice_turn.booking.name == "Aman Patel"


def test_first_visit_answer_cannot_overwrite_the_booking_name():
    from clinic_agent.core.voice_dialogue import Booking, collect

    booking = collect(Booking(name="John Miller", dob="05/18/1991"), "Yes. This is my first visit.",
                      "patient_status", date(2026, 12, 13), patient_status_asked=True)
    assert (booking.name, booking.new_patient) == ("John Miller", True)


@pytest.mark.parametrize("answers", [
    ("Aman Patel and date of birth is nineteen June two thousand seven.",),
    ("Aman Patel. Date of birth is nineteen June two thousand seven.",),
    ("Aman Patel.", "Nineteenth June two thousand seven."),
    ("The name on the booking is Aman Patel.", "Nineteenth June two thousand seven."),
    ("Nineteenth June two thousand seven.", "Aman Patel."),
])
def test_reschedule_collects_name_and_birth_date_in_one_or_multiple_turns(answers):
    driver = conversation("")
    def utterance(text):
        return driver.send(ev.FinalTranscript(text=text, local_date="2026-12-13"))

    prompt, = utterance("I wanted to reschedule my appointment if that’s possible.")
    assert "name" in prompt.text
    for answer in answers[:-1]:
        question = next(action for action in utterance(answer) if isinstance(action, Speak))
        assert ("name" if answer.startswith("Nineteenth") else "date of birth") in question.text
    verify = next(action for action in utterance(answers[-1]) if isinstance(action, InvokeTool))
    assert verify.name == "verify_identity"
    assert verify.arguments == {"name": "Aman Patel", "date_of_birth": "06/19/2007"}


@pytest.mark.parametrize("correction,fields", [
    ("Aman Patel", {"name": "Aman Patel", "date_of_birth": "06/19/2007"}),
    ("Nineteenth June two thousand six.", {"name": "Arman Patel", "date_of_birth": "06/19/2006"}),
    ("Arman Patel and date of birth is nineteen June two thousand seven.", None),
])
def test_reschedule_correction_uses_preserved_fields_and_skips_duplicate_lookup(correction, fields):
    driver = conversation("")
    def utterance(text):
        return driver.send(ev.FinalTranscript(text=text, local_date="2026-12-13"))

    utterance("Please reschedule my appointment.")
    lookup = next(action for action in utterance("Arman Patel and date of birth is nineteen June two thousand seven.")
                  if isinstance(action, InvokeTool))
    reply, = driver.send(ev.ToolCompleted(tool_call_id=lookup.tool_call_id, name=lookup.name,
                                         ok=False, http_status=403))
    assert "correct the name or date of birth" in reply.text
    actions = utterance(correction)
    if fields is None:
        assert not any(isinstance(a, InvokeTool) for a in actions)
        assert "front desk" in next(a.text for a in actions if isinstance(a, Speak))
    else:
        retry = next(action for action in actions if isinstance(action, InvokeTool))
        assert retry.arguments == fields


def test_booking_confirmation_keeps_conditional_assent_out_of_the_write():
    from clinic_agent.core.voice_dialogue import confirms_appointment

    assert confirms_appointment("Yes. Please confirm.")
    assert not confirms_appointment("Yes, but please make it later.")


def generate(driver, content, *, played=True, finish="stop"):
    request = driver.state.request_id
    assert request
    for offset in range(0, len(content), 7):
        assert not driver.send(ev.LLMTextDelta(request_id=request, text=content[offset:offset + 7]))
    result = driver.send(ev.LLMCompleted(request_id=request, text=content, finish_reason=finish))
    speech, = result
    assert isinstance(speech, Speak) and speech.final
    if played:
        driver.send(ev.BotStartedSpeaking(utterance_id=speech.utterance_id))
        driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
    return speech


def complete(driver, tool, **result):
    assert isinstance(tool, InvokeTool)
    follow_up, = driver.send(ev.ToolCompleted(tool_call_id=tool.tool_call_id, name=tool.name, ok=True, result=result))
    assert isinstance(follow_up, StartLLM)


def test_incident_replay_preserves_intake_and_speaks_once():
    driver = conversation()
    say(driver, "I wanted an appointment.")
    honest = "Sure, whose name should I put on the appointment?"
    assert generate(driver, honest).text == honest
    say(driver, "Tomorrow.")
    assert driver.state.voice_turn.booking.day == "2026-12-13"
    generate(driver, "What name should I put on the appointment?")
    for text in ("uh", "you", "um..."):
        assert say(driver, text) == []
    say(driver, "Con.")
    assert driver.state.voice_turn.goal == "verify_name"
    generate(driver, "Did I hear your name correctly as Con?")
    say(driver, "Yes.")
    generate(driver, "What's your date of birth?")
    say(driver, "19 June 1997.")
    spoken = generate(driver, "Got it. Is this your first visit with us? And what is the "
                     "reason for your visit? (Waiting for your response) We need to wait........"
                     "Could you tell me the reason? How can we help with your visit?")
    assert spoken.text == "Got it. Is this your first visit with us?"
    assert spoken.guard_reason == "meta_text"
    assert driver.state.messages[-1]["content"] == spoken.text
    say(driver, "I've been here before.")
    assert driver.state.voice_turn.booking.new_patient is False
    assert driver.state.voice_turn.goal == "reason"


TAILS = (
    "(Waiting for your response)", "[waiting]", "<think>another answer</think>",
    "\nCaller: hi", "\nUser: hi", "\nAssistant: another question", "\nAnalysis: repeat",
    "We need to wait for the user answer", ".....", "Did you hear me? Did you hear me?",
    "I said hello! I said hello!", "Here is a very long unrelated explanation " * 15,
    "Any other information? Another question?", "A half finished second sentence",
    "The time is four. There are many more things to say. The caller should keep waiting.",
)

@pytest.mark.parametrize(("garbage", "tail"), tuple(product(
    ("\u200b", "\ufeff", "\u2060", "\u202e", "\x00", "\u202f", "\u200d", "\u00a0"), TAILS
)))
def test_adversarial_completions_stay_out_of_playback(garbage, tail):
    driver = conversation()
    say(driver, "I need an appointment.")
    result = generate(driver, f"Could you tell me{garbage} your name? {tail}")
    assert result.text == "Could you tell me your name?"
    assert result.guard_reason
    assert driver.state.messages[-1]["content"] == result.text


def test_model_does_not_get_to_combine_two_fields_in_one_question():
    reply, reason = approved_speech("Is this your first visit and why are you here?",
                                    VoiceTurn(today=date(2026, 12, 12), goal="patient_status"))
    assert reason == "wrong_question"
    assert reply == "Is this your first visit with us?"


@pytest.mark.parametrize("interruption", ["none", "early_yes", "no_audio", "delayed_final", "barge_in", "side_question"])
def test_booking_requires_played_exact_readback_and_fresh_yes(interruption):
    driver = conversation()
    for said, answer in [
        ("I need an appointment tomorrow.", "What is your name?"),
        ("Anita Singh.", "May I have your date of birth?"),
        ("20 June 1997.", "Is this your first visit here?"),
        ("No, this is my first visit.", "What brings you in?"),
    ]:
        say(driver, said)
        generate(driver, answer)
    check, = say(driver, "A routine checkup.")
    assert check.name == "check_availability" and check.arguments["date"] == "2026-12-13"
    complete(driver, check, slots=[
        {"slot_id": 77, "provider_name": "Dr. Anita Bose", "display_time": "Sunday, December 13 at 10:00 AM"},
    ])
    generate(driver, "Sunday, December 13 at 10:00 AM with Dr. Anita Bose. Would that work?")
    hold, = say(driver, "First.")
    assert hold.name == "hold_slot" and hold.arguments == {"slot_id": 77}
    complete(driver, hold, hold_id="exact-live-hold")
    summary = "I have Sunday, December 13 at 10:00 AM with Dr. Anita Bose on hold. Shall I book that?"
    speech = generate(driver, summary, played=interruption == "none")
    if interruption != "none":
        if interruption == "barge_in":
            driver.send(ev.BotStartedSpeaking(utterance_id=speech.utterance_id))
            driver.send(ev.UserInterrupted())
            driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id, completed=False))
        elif interruption == "no_audio":
            driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
        elif interruption == "delayed_final":
            driver.send(ev.BotStartedSpeaking(utterance_id=speech.utterance_id))
            driver.send(ev.SpeechStarted())
            driver.send(ev.SpeechStopped())
            driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
        elif interruption == "side_question":
            say(driver, "What time is it?", clock="2:05 PM IST")
            assert generate(driver, "It's 2:05 PM IST.").text == "It's 2:05 PM IST."
        assert not any(isinstance(action, InvokeTool) for action in say(driver, "Yes."))
        generate(driver, summary)
    confirm, = say(driver, "Yes, please.")
    assert confirm.name == "confirm_booking"
    assert confirm.arguments["hold_id"] == "exact-live-hold"
    assert confirm.arguments["new_patient"] is True
    assert say(driver, "Thanks.") == []
    complete(driver, confirm, confirmation_id="SYNTHETIC-RECEIPT")
    spoken = generate(driver, "You're all set. Your reference is SYNTHETIC-RECEIPT.")
    assert "SYNTHETIC-RECEIPT" in spoken.text
    assert driver.state.voice_turn.booking is None


def test_model_cannot_create_booking_directly():
    driver = conversation()
    say(driver, "Can you help with paperwork?")
    request = driver.state.request_id
    assert not driver.send(ev.LLMToolUse(request_id=request, tool_call_id="write", name="confirm_booking",
                                       arguments={"hold_id": "invented"}))
    reply = generate(driver, "I have booked your appointment.")
    assert "booked" not in reply.text


@pytest.mark.parametrize(("question", "topic", "department"), [
    ("Who are your doctors?", "providers", ""),
    ("Which cardiologists do you have?", "providers", "Cardiology"),
    ("What are the cardiology OPD hours tomorrow?", "hours", "Cardiology"),
    ("Do you accept this insurance?", "insurance", ""),
])
def test_specific_hospital_facts_require_lookup(question, topic, department):
    driver = conversation()
    action, = say(driver, question)
    assert action.name == "get_clinic_info"
    assert action.arguments.get("department", "") == department
    assert action.arguments["topic"] == topic
    if topic == "hours":
        assert action.arguments["date"] == "2026-12-13"
    complete(driver, action, topic=topic, content=None)
    result = generate(driver, "We do not know all the details. This hospital is definitely open 24 hours.")
    assert result.guard_reason == "missing_source"
    assert "24 hours" not in result.text


def test_conversational_side_answer_uses_model_wording_without_losing_intake():
    driver = conversation()
    say(driver, "I would like to book an appointment tomorrow.")
    generate(driver, "What name should I use?")
    say(driver, "What does OPD mean?")
    phrase = "OPD stands for outpatient department. It's where you can see a clinician without staying overnight."
    assert generate(driver, phrase).text == phrase
    assert driver.state.voice_turn.booking.day == "2026-12-13"
    say(driver, "My name is Zara Khan.")
    assert driver.state.voice_turn.goal == "dob"


def test_clock_and_hours_reject_plausible_but_wrong_model_facts():
    driver = conversation()
    say(driver, "What time is it?", clock="4:24 PM IST")
    speech = generate(driver, "It's 4:14 PM IST.")
    assert speech.text == "It's 4:24 PM IST."
    action, = say(driver, "What are your OPD hours?")
    fact = "Published OPD appointment hours for 12 December 2026 are 9:30 AM to 1:30 PM IST."
    complete(driver, action, topic="hours", content=fact)
    speech = generate(driver, "The entire hospital is open from 9:30 AM to 1:30 PM IST.")
    assert speech.text == fact


def test_clean_multilingual_speech_preserves_letters_and_removes_controls():
    voice = VoiceTurn(today=date(2026, 12, 12))
    spoken, _ = approved_speech("नमस्ते\u200b, मैं आपकी कैसे मदद कर सकता हूँ?", voice)
    assert spoken == "नमस्ते, मैं आपकी कैसे मदद कर सकता हूँ?"



def test_agreeing_to_staff_help_after_missing_policy_starts_handoff():
    driver = conversation()
    action, = say(driver, "Do you accept this insurance?")
    complete(driver, action, topic="insurance", content=None)
    generate(driver, "Yes, we accept every insurance provider.")
    prompt, = say(driver, "Yes, please.")
    transfer, = driver.send(ev.BotStoppedSpeaking(utterance_id=prompt.utterance_id))
    assert isinstance(transfer, TransferToHuman)
    assert transfer.reason == "clinic_info_unavailable"


def test_roster_does_not_imply_availability():
    turn = VoiceTurn(today=date(2026, 12, 12), lookup="found", info="providers",
                     facts="Dr. Ananya Rao — General Medicine")
    spoken, reason = approved_speech("Dr. Ananya Rao is available today.", turn)
    assert spoken == "The directory lists Dr. Ananya Rao."
    assert reason == "unverified_provider_claim"



def test_separate_unpunctuated_prompt_cannot_collect_a_second_field():
    turn = VoiceTurn(today=date(2026, 12, 12), goal="patient_status")
    spoken, reason = approved_speech("Please tell me your date of birth. Is this your first visit?", turn)
    assert spoken == "Is this your first visit with us?"
    assert reason == "extra_request"



def test_location_fallback_stays_short_and_uses_directory_address():
    turn = VoiceTurn(today=date(2026, 12, 12), lookup="found", info="location",
                     facts="Milton Hospital, Bengaluru. Reception is on the ground floor. "
                           "Paediatrics is in OPD D. Orthopaedics is in OPD C.")
    spoken, reason = approved_speech("We're located at 23 Fake Street, Delhi.", turn)
    assert spoken == "Milton Hospital, Bengaluru."
    assert reason == "location_mismatch"



def test_rejected_open_answer_can_be_repaired_once_before_speech():
    driver = conversation()
    say(driver, "What does OPD mean?")
    repair, = driver.send(ev.LLMCompleted(request_id=driver.state.request_id,
                                          text="<think>private reasoning</think>"))
    assert isinstance(repair, StartLLM)
    assert driver.state.voice_turn.repair_attempted
    assert "Voice mode: speech only" in repair.context_note
    plain = "OPD stands for outpatient department."
    assert generate(driver, plain).text == plain
    say(driver, "What does a referral mean?")
    repair, = driver.send(ev.LLMCompleted(request_id=driver.state.request_id, text="<think>private</think>"))
    assert isinstance(repair, StartLLM)
    assert generate(driver, "<think>private again</think>").text == "Could you say that another way so I can help?"



@pytest.mark.parametrize(("answer", "new_patient"), [
    ("Yes it is.", True),
    ("Yes, it is!", True),
    ("Yes. It is.", True),
    ("It is Yes.", True),
    ("It is. Yes.", True),
    ("I am, yes.", True),
    ("Yeah.", True),
    ("It is.", True),
    ("हाँ।", True),
    ("No.", False),
    ("No, it isn't.", False),
    ("No. It isn’t.", False),
    ("It isn't. No.", False),
    ("No, it isn't my first visit.", False),
    ("I've been here before.", False),
])
def test_short_patient_status_reply_answers_played_first_visit_question(answer, new_patient):
    driver = conversation()
    for utterance, prompt in [
        ("I'd like to book an appointment tomorrow.", "What name should I use?"),
        ("Whatever.", "Could you tell me your full name?"),
        ("Con.", "Did I hear your name correctly as Con?"),
        ("Yes.", "What's your date of birth?"),
        ("18th May 1997", "Will this be your first visit here?"),
    ]:
        say(driver, utterance)
        if utterance == "Whatever.":
            assert driver.state.voice_turn.goal == "name"
            assert not driver.state.voice_turn.booking.candidate_name
        assert generate(driver, prompt).text == prompt
    actions = say(driver, answer)
    assert any(isinstance(action, StartLLM) for action in actions)
    assert not any(isinstance(action, InvokeTool) for action in actions)
    assert driver.state.voice_turn.booking.new_patient is new_patient
    assert driver.state.voice_turn.booking.day == "2026-12-13"
    assert driver.state.voice_turn.goal == "reason"
    followup = "आप किस वजह से डॉक्टर से मिलना चाहते हैं?" if answer == "हाँ।" else "What brings you in?"
    assert generate(driver, followup).text == followup


@pytest.mark.parametrize("question", [
    "Have you been here before?",
    "Is this your first visit or have you been here before?",
    "Is this not your first visit here?",
])
def test_patient_status_uses_a_question_where_yes_means_first_visit(question):
    turn = VoiceTurn(today=date(2026, 12, 12), goal="patient_status")
    spoken, reason = approved_speech(question, turn)
    assert spoken == "Is this your first visit with us?"
    assert reason == "wrong_question"


@pytest.mark.parametrize("interrupt", ["not_played", "cut_short", "side_question", "conditional_answer", "conflicting_answer"])
def test_contextual_status_answer_needs_an_unambiguous_first_visit_prompt(interrupt):
    driver = conversation()
    for utterance, prompt in [
        ("I'd like to book an appointment.", "What's your name?"),
        ("Anita Singh.", "What's your date of birth?"),
    ]:
        say(driver, utterance)
        generate(driver, prompt)
    say(driver, "18th May 1997")
    line = generate(driver, "Are you a new patient here?", played=interrupt in ("side_question", "conditional_answer", "conflicting_answer"))
    if interrupt == "cut_short":
        driver.send(ev.BotStartedSpeaking(utterance_id=line.utterance_id))
        driver.send(ev.BotStoppedSpeaking(utterance_id=line.utterance_id, completed=False))
    elif interrupt == "side_question":
        say(driver, "What does OPD mean?")
        generate(driver, "It's the outpatient department. Does that answer your question?")
    ambiguous = {"conditional_answer": "Yes, but I'm not sure.", "conflicting_answer": "Yes. No."}
    actions = say(driver, ambiguous.get(interrupt, "Yes. It is."))
    if interrupt in ambiguous:
        speech = next(action for action in actions if isinstance(action, Speak))
        assert "returning patient" in speech.text
    assert driver.state.voice_turn.booking.new_patient is None
    assert driver.state.voice_turn.goal == "patient_status"


def test_inline_symptom_misheard_name_invalid_dob_and_yes_i_am():
    driver = conversation()
    # Turn 1: inline reason + day captured upfront and warm 3-sentence reply kept intact
    say(driver, "I was having some leg pain today so I was thinking if I could get an appointment.")
    assert driver.state.voice_turn.booking.reason == "leg pain"
    assert driver.state.voice_turn.booking.day == "2026-12-12"
    warm = "I'm sorry to hear you're in pain. I can definitely help book an appointment for that. What is your name, please?"
    assert generate(driver, warm).text == warm

    # Turn 2: misheard English noise word after "My name is" must NOT be locked in as patient name
    say(driver, "My name is gone.")
    assert driver.state.voice_turn.booking.name == ""
    assert driver.state.voice_turn.booking.candidate_name == ""
    assert driver.state.voice_turn.goal == "name"
    generate(driver, "Could you share your full name?")

    # Turn 3: single-word real name routes through confirmation instead of blind lock-in
    say(driver, "My name is Vashisht.")
    assert driver.state.voice_turn.booking.candidate_name == "Vashisht"
    assert driver.state.voice_turn.goal == "verify_name"
    generate(driver, "Did I hear your name correctly as Vashisht?")
    say(driver, "Yes.")
    assert driver.state.voice_turn.booking.name == "Vashisht"
    assert driver.state.voice_turn.goal == "dob"
    generate(driver, "Could you tell me your date of birth?")

    # Turn 4: out-of-range year & missing year set dob_issue hints instead of confusing LLM
    say(driver, "15th March year is 1865.")
    assert driver.state.voice_turn.booking.dob == ""
    assert driver.state.voice_turn.booking.dob_issue == "invalid_year"
    generate(driver, "Could you repeat your full date of birth?")
    say(driver, "March 17,")
    assert driver.state.voice_turn.booking.dob_issue == "missing_year"
    generate(driver, "Could you give me your complete date of birth including the year?")
    say(driver, "19 June 2007.")
    assert driver.state.voice_turn.booking.dob == "06/19/2007"
    assert driver.state.voice_turn.booking.dob_issue == ""
    assert driver.state.voice_turn.goal == "patient_status"
    generate(driver, "Are you visiting us for the first time?")

    # Turn 5: "Yes I am." succeeds on first try and skips straight to check_availability (reason+day saved)
    actions = say(driver, "Yes I am.")
    assert driver.state.voice_turn.booking.new_patient is True
    assert any(isinstance(a, InvokeTool) and a.name == "check_availability" for a in actions)


def test_partial_phrased_timings_question_still_looks_up_hours():
    driver = conversation()
    action, = say(driver, "I to know the timings of the hospital.")
    assert action.name == "get_clinic_info"
    assert action.arguments["topic"] == "hours"


def test_l3_safety_blocks_clinical_diagnosis_and_drugs_in_open_replies():
    turn = VoiceTurn(today=date(2026, 12, 12))
    diag, _ = approved_speech("Sounds like gas and acidity.", turn)
    med, _ = approved_speech("Take Dolo 650 mg twice a day.", turn)
    assert "gas" not in diag.lower()
    assert "dolo" not in med.lower()


def test_hindi_bilingual_booking_intake_and_questions():
    driver = conversation()
    say(driver, "नमस्ते, मुझे कल का अपॉइंटमेंट चाहिए।")
    assert driver.state.voice_turn.lang == "hi"
    assert driver.state.voice_turn.booking.day == "2026-12-13"
    q_name = "नमस्ते! अपॉइंटमेंट के लिए आपका पूरा नाम क्या है?"
    assert generate(driver, q_name).text == q_name

    say(driver, "मेरा नाम वशिष्ठ शर्मा है।")
    assert driver.state.voice_turn.booking.name == "वशिष्ठ शर्मा"
    q_dob = "धन्यवाद! कृपया अपनी जन्म तिथि बताएं।"
    assert generate(driver, q_dob).text == q_dob

    say(driver, "१९ जून २००७")
    assert driver.state.voice_turn.booking.dob == "06/19/2007"
    q_status = "क्या यह अस्पताल में आपकी पहली विज़िट है?"
    assert generate(driver, q_status).text == q_status

    say(driver, "हाँ जी।")
    assert driver.state.voice_turn.booking.new_patient is True
    q_reason = "किस वजह से डॉक्टर से मिलना है?"
    assert generate(driver, q_reason).text == q_reason

@pytest.mark.parametrize("claim", [
    "I’m sorry, we’re closed on Sundays, but I can definitely get you in for Monday the 14th.",
    "There are available slots tomorrow.",
    "I can fit you in on Monday.",
    "The clinic is fully booked tomorrow.",
])
def test_intake_cannot_promise_availability_before_slot_lookup(claim):
    driver = conversation()
    say(driver, "I'd like to book an appointment tomorrow.")
    utterance = generate(driver, claim + " May I have your name?")
    assert utterance.text == "What name should I use for the appointment?"
    assert utterance.guard_reason == "unverified_availability_claim"
    assert driver.state.voice_turn.booking.day == "2026-12-13"

@pytest.mark.parametrize(("candidate", "reason"), [
    ("कल के लिए कौन सा दिन ठीक रहेगा?", "wrong_question"),
    ("What's your full name?", "language_mismatch"),
])
def test_rejected_hindi_intake_question_uses_a_hindi_fallback(candidate, reason):
    driver = conversation()
    say(driver, "नमस्ते, मुझे कल का अपॉइंटमेंट चाहिए।")
    speech = generate(driver, candidate)
    assert speech.text == "अपॉइंटमेंट के लिए आपका पूरा नाम क्या है?"
    assert speech.guard_reason == reason

@pytest.mark.parametrize(("question", "day"), [
    ("I wanted to know whether I could pull up tomorrow for an appointment.", "2026-12-13"),
    ("Do you have an appointment on Monday?", "2026-12-14"),
    ("Any appointments today?", "2026-12-12"),
    ("क्या कल अपॉइंटमेंट मिल सकता है?", "2026-12-13"),
])
def test_dated_availability_question_does_not_start_patient_intake(question, day):
    driver = conversation()
    action, = say(driver, question)
    assert isinstance(action, InvokeTool)
    assert action.name == "check_availability"
    assert action.arguments == {"date": day}
    assert driver.state.voice_turn.booking is None


def availability_result(driver, tool, count, *, ok=True):
    speech, = driver.send(ev.ToolCompleted(tool_call_id=tool.tool_call_id, name=tool.name, ok=ok,
                                          result={"count": count}, http_status=200 if ok else 503))
    assert isinstance(speech, Speak) and speech.final
    return speech


def test_empty_day_offers_to_check_another_date_without_collecting_identity():
    driver = conversation()
    sunday, = say(driver, "Could I come in for an appointment tomorrow?")
    speech = availability_result(driver, sunday, 0)
    assert speech.text == "I don't see an open appointment for tomorrow. What day should I check next?"
    assert driver.state.voice_turn.booking is None
    assert not driver.state.escalated
    driver.send(ev.BotStartedSpeaking(utterance_id=speech.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
    monday, = say(driver, "How about Monday?")
    assert monday.name == "check_availability" and monday.arguments == {"date": "2026-12-14"}


def test_available_day_is_kept_when_caller_decides_to_book():
    driver = conversation()
    tool, = say(driver, "Do you have slots tomorrow?")
    speech = availability_result(driver, tool, 3)
    assert speech.text == "I can see open appointments for tomorrow. Would you like to book for that day?"
    driver.send(ev.BotStartedSpeaking(utterance_id=speech.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
    actions = say(driver, "Yes, please.")
    assert not any(isinstance(action, InvokeTool) for action in actions)
    assert driver.state.voice_turn.booking.day == "2026-12-13"
    assert driver.state.voice_turn.goal == "name"


def test_early_yes_does_not_begin_booking_from_an_unplayed_preview():
    driver = conversation()
    tool, = say(driver, "Any appointments tomorrow?")
    availability_result(driver, tool, 3)
    actions = say(driver, "Yes.")
    assert not any(isinstance(action, InvokeTool) for action in actions)
    assert driver.state.voice_turn.booking is None


def test_failed_availability_read_is_not_reported_as_a_full_schedule():
    driver = conversation()
    tool, = say(driver, "Do you have openings tomorrow?")
    speech = availability_result(driver, tool, 0, ok=False)
    assert "couldn't check appointment availability" in speech.text
    assert driver.state.voice_turn.booking is None
    assert speech.guard_reason == "missing_source"

def _same_time_offer():
    driver = conversation()
    for said, reply in (
        ("I need an appointment Monday.", "What is your name?"),
        ("Anita Singh.", "May I have your date of birth?"),
        ("22 May 1996.", "Is this your first visit here?"),
        ("Yes, it is.", "What brings you in?"),
    ):
        say(driver, said)
        generate(driver, reply)
    lookup, = say(driver, "A routine checkup.")
    complete(driver, lookup, count=2, slots=[
        {"slot_id": 77, "provider_name": "Dr. Ananya Rao", "display_time": "Monday, December 14 at 9:30 AM"},
        {"slot_id": 88, "provider_name": "Dr. Vikram Menon", "display_time": "Monday, December 14 at 9:30 AM"},
    ])
    line = generate(driver, "Monday, December 14 at 9:30 AM with Dr. Ananya Rao or Dr. Vikram Menon. Which time works for you?")
    assert line.guard_reason == "same_time_requires_doctor"
    assert "Which doctor" in line.text
    return driver


@pytest.mark.parametrize(("said", "slot_id"), [
    ("The first option sounds good", 77),
    ("I'll take the first one, please.", 77),
    ("The second option works for me.", 88),
    ("Option 2, please.", 88),
    ("with Ananya Rao.", 77),
    ("Dr. Rao please.", 77),
    ("Vikram Menon.", 88),
    ("9:30 with Ananya Rao.", 77),
    ("9:30 Ananya Rao.", 77),
    ("Ananya Rao at 9:30 please.", 77),
    ("पहला वाला ठीक है।", 77),
    ("Nine thirty with Ananya Rao.", 77),
    ("with Dr. Vikram Menon at 9:30 am.", 88),
])
def test_natural_slot_selection_uses_only_the_offered_slot(said, slot_id):
    driver = _same_time_offer()
    hold, = say(driver, said)
    assert isinstance(hold, InvokeTool) and hold.name == "hold_slot"
    assert hold.arguments == {"slot_id": slot_id}


@pytest.mark.parametrize("said", [
    "9:30.", "Earlier.", "The first or second option.", "First and second.",
    "No, not the first option.", "First option with Vikram Menon.",
    "9:30 with Dr. Outside.", "9:30 and 10:30 with Ananya Rao.",
    "9:30 with Dr Ananya Rao and Dr Vikram Menon.",
])
def test_ambiguous_or_conflicting_choice_never_holds_a_slot(said):
    driver = _same_time_offer()
    question, = say(driver, said)
    assert isinstance(question, Speak)
    assert "Both are at the same time" in question.text
    assert question.text.count("9:30") == 0


def test_misheard_name_needs_confirmation_after_the_prompt_plays():
    driver = _same_time_offer()
    question, = say(driver, "with anon yaro.")
    assert isinstance(question, Speak)
    assert question.text == "Did you mean the appointment with Dr. Ananya Rao?"
    driver.send(ev.BotStartedSpeaking(utterance_id=question.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=question.utterance_id))
    hold, = say(driver, "Yes, please.")
    assert hold.name == "hold_slot" and hold.arguments == {"slot_id": 77}


def test_early_yes_is_not_an_answer_to_unplayed_name_clarification():
    driver = _same_time_offer()
    say(driver, "with anon yaro.")
    assert not any(isinstance(action, InvokeTool) for action in say(driver, "Yes."))
    actions = say(driver, "The second option.")
    hold, = [action for action in actions if isinstance(action, InvokeTool)]
    assert hold.name == "hold_slot" and hold.arguments == {"slot_id": 88}


def test_unclear_slot_selection_has_a_bounded_handoff():
    driver = _same_time_offer()
    for phrase in ("I am unsure.", "9:30."):
        speech, = say(driver, phrase)
        assert isinstance(speech, Speak)
        driver.send(ev.BotStartedSpeaking(utterance_id=speech.utterance_id))
        driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
    speech, = say(driver, "Take any of those, maybe.")
    assert "front desk" in speech.text
    transfer, = driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
    assert isinstance(transfer, TransferToHuman)
    assert transfer.reason == "slot_choice_unclear"


def test_third_party_intake_keeps_the_patient_and_consistent_spoken_birth_year():
    driver = conversation()
    lookup, = say(driver, "I wanted an appointment for my father today. Is that available?")
    assert lookup.name == "check_availability"
    assert driver.state.voice_turn.booking is None
    assert driver.state.voice_turn.preview.for_whom == "father"
    preview = availability_result(driver, lookup, 2)
    driver.send(ev.BotStartedSpeaking(utterance_id=preview.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=preview.utterance_id))
    say(driver, "Yes, please.")
    name_prompt = generate(driver, "May I have your name, dear?")
    assert name_prompt.text == "What is your father's full name?"
    say(driver, "Anand Sharma.")
    assert generate(driver, "May I have your date of birth?").text == "Could you tell me your father's full date of birth?"
    say(driver, "22 May 96 1996.")
    assert driver.state.voice_turn.booking.dob == "05/22/1996"
    question = generate(driver, "Is this your first visit with us?")
    assert question.text == "Is this your father's first visit with us?"
    say(driver, "Yes.")
    assert driver.state.voice_turn.booking.new_patient is True
    generate(driver, "What brings your father in?")
    lookup, = say(driver, "He wants to see a general physician.")
    complete(driver, lookup, count=3, slots=[
        {"slot_id": 88, "provider_name": "Dr. Vikram Menon", "specialty": "Cardiology",
         "display_time": "Saturday, December 12 at 9:30 AM"},
        {"slot_id": 90, "provider_name": "Dr. Arjun Patel", "specialty": "Orthopaedics",
         "display_time": "Saturday, December 12 at 9:30 AM"},
        {"slot_id": 77, "provider_name": "Dr. Ananya Rao", "specialty": "General Medicine",
         "display_time": "Saturday, December 12 at 10:30 AM"},
    ])
    assert [slot.id for slot in driver.state.voice_turn.booking.slots] == [77]


@pytest.mark.parametrize("model_available", [True, False])
def test_booking_for_father_after_opening_question_keeps_patient_identity(model_available):
    driver = conversation()
    say(driver, "Hey. I wanted to book an appointment today if that's possible.")
    generate(driver, "What name should I use for the appointment?")
    say(driver, "This appointment is for my father.")
    assert driver.state.voice_turn.booking.for_whom == "father"
    assert not driver.state.voice_turn.booking.name
    assert generate(driver, "Could you share your father's name for the booking?").text.endswith("for the booking?")
    say(driver, "His name is John Miller.")
    if model_available:
        # A generic question can frame the booking correctly yet request the caller's DOB.
        reply = generate(driver, "For your father's booking, could you tell me your date of birth?")
    else:
        actions = driver.send(ev.LLMFailed(request_id=driver.state.request_id, error="429"))
        reply = next(action for action in actions if isinstance(action, Speak))
        assert not any(isinstance(action, TransferToHuman) for action in actions)
    assert reply.text == "Could you tell me your father's full date of birth?"
    say(driver, "Nineteenth June.")
    turn = driver.state.voice_turn
    assert turn.booking.name == "John Miller"
    assert turn.booking.day == turn.today.isoformat()
    assert turn.booking.dob_issue == "missing_year"
    assert "your father's full date of birth, including the year" in approved_speech("", turn)[0]


def test_changing_booking_patient_discards_previous_patient_details():
    driver = conversation()
    say(driver, "I need an appointment tomorrow.")
    generate(driver, "What name should I use for the appointment?")
    say(driver, "My name is Jane Miller.")
    generate(driver, "What's your date of birth?")
    say(driver, "Twenty first May nineteen seventy two.")
    generate(driver, "Is this your first visit with us?")
    say(driver, "Actually, this appointment is for my father.")
    assert generate(driver, "What is your father's full name?").text == "What is your father's full name?"
    say(driver, "My name is Jane Miller.")
    assert generate(driver, "What is your father's full name?").text == "What is your father's full name?"
    booking = driver.state.voice_turn.booking
    assert (booking.for_whom, booking.name, booking.dob, booking.new_patient, booking.day) == (
        "father", "", "", None, "2026-12-13",
    )


def test_family_booking_completes_without_language_model_after_rate_limit():
    driver = conversation("")

    def caller(text):
        return driver.send(ev.FinalTranscript(text=text, local_date="2026-12-13"))

    def play(actions):
        assert not any(isinstance(action, (StartLLM, TransferToHuman)) for action in actions)
        reply = next(action for action in actions if isinstance(action, Speak))
        driver.send(ev.BotStartedSpeaking(utterance_id=reply.utterance_id))
        driver.send(ev.BotStoppedSpeaking(utterance_id=reply.utterance_id, completed=True))
        return reply.text

    caller("Hey. I wanted to book an appointment for my mother.")
    assert "mother's full name" in play(driver.send(ev.LLMFailed(request_id=driver.state.request_id, error="429")))
    assert "mother's full date of birth" in play(caller("My mom's full name is Asha Rao."))
    assert "mother's first visit" in play(caller("Twenty first May nineteen seventy two."))
    play(caller("Yes, this is her first visit."))
    play(caller("She'd like a General Medicine checkup."))
    availability = next(action for action in caller("Thursday.") if isinstance(action, InvokeTool))
    assert availability.name == "check_availability"
    slot = {"slot_id": 77, "provider_name": "Dr. Ananya Rao", "specialty": "General Medicine",
            "display_time": "Thursday, December 17 at 9:30 AM"}
    play(driver.send(ev.ToolCompleted(tool_call_id=availability.tool_call_id, name=availability.name, ok=True,
                                      result={"count": 1, "slots": [slot]})))
    hold = next(action for action in caller("The first option.") if isinstance(action, InvokeTool))
    assert hold.name == "hold_slot"
    assert "9:30 AM" in play(driver.send(ev.ToolCompleted(tool_call_id=hold.tool_call_id, name=hold.name, ok=True,
                                                        result={"hold_id": "hold-family"})))
    confirm = next(action for action in caller("Yes. Please confirm.") if isinstance(action, InvokeTool))
    assert confirm.name == "confirm_booking"
    assert confirm.arguments["patient_name"] == "Asha Rao"
    assert "APT-FAMILY" in play(driver.send(ev.ToolCompleted(tool_call_id=confirm.tool_call_id, name=confirm.name,
                                                         ok=True, result={"confirmation_id": "APT-FAMILY"})))


@pytest.mark.parametrize("text", ["22 May 94 1996", "22 May 96"])
def test_uncertain_birth_year_is_never_inferred(text):
    from clinic_agent.core.voice_dialogue import parse_dob_status
    dob, issue = parse_dob_status(text, date(2026, 12, 12))
    assert not dob and issue


def test_empty_booking_day_does_not_claim_the_hospital_is_fully_booked():
    driver = conversation()
    for said, reply in (
        ("I need an appointment tomorrow.", "What is your name?"),
        ("Anita Singh.", "May I have your date of birth?"),
        ("22 May 1996.", "Is this your first visit here?"),
        ("Yes.", "What brings you in?"),
    ):
        say(driver, said)
        generate(driver, reply)
    lookup, = say(driver, "General checkup.")
    line, = driver.send(ev.ToolCompleted(tool_call_id=lookup.tool_call_id, name=lookup.name, ok=True,
                                       result={"count": 0, "slots": []}))
    assert isinstance(line, Speak)
    assert line.text == "I don't see an open appointment for that day. What other day should I check?"

def test_rejecting_both_options_returns_to_the_date_without_handoff():
    driver = _same_time_offer()
    speech, = say(driver, "No, thank you.")
    assert isinstance(speech, Speak)
    assert driver.state.voice_turn.goal == "date"
    assert not driver.state.voice_turn.booking.slots
    assert not driver.state.transferring

def test_read_only_availability_does_not_feed_slot_options_into_intake():
    driver = conversation()
    lookup, = say(driver, "I wanted an appointment for my father today. Is that available?")
    speech, = driver.send(ev.ToolCompleted(
        tool_call_id=lookup.tool_call_id, name=lookup.name, ok=True,
        result={"count": 1, "slots": [{"slot_id": 77, "provider_name": "Dr. Ananya Rao"}]},
    ))
    driver.send(ev.BotStartedSpeaking(utterance_id=speech.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=speech.utterance_id))
    actions = say(driver, "Yes please.")
    start, = [action for action in actions if isinstance(action, StartLLM)]
    assert "Ananya Rao" not in str(start.messages)
    prompt = generate(driver, "May I have your father's name and which of the two Monday slots you'd prefer?")
    assert prompt.text == "What is your father's full name?"
    assert prompt.guard_reason == "mixed_intake_and_slot_choice"


@pytest.mark.parametrize("broad_question", [
    "What all doctors are available today?",
    "What doctors are available today?",
])
def test_doctor_availability_broadens_department_without_restarting_intake(broad_question):
    driver = conversation()
    for said, reply in (
        ("I wanted an appointment today.", "What name should I use for the appointment?"),
        ("Anita Singh.", "May I have your date of birth?"),
        ("22 May 1996.", "Is this your first visit here?"),
        ("Yes.", "Which doctor or department would you like to see?"),
    ):
        say(driver, said)
        generate(driver, reply)

    scoped, = say(driver, "What general medicine doctor is available?")
    assert scoped.arguments == {"date": "2026-12-12", "department": "General Medicine"}
    scoped_empty = availability_result(driver, scoped, 0)
    assert "in General Medicine" in scoped_empty.text
    driver.send(ev.BotStartedSpeaking(utterance_id=scoped_empty.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=scoped_empty.utterance_id))

    broad, = say(driver, broad_question)
    assert broad.arguments == {"date": "2026-12-12"}
    all_empty = availability_result(driver, broad, 0)
    assert "across the hospital" in all_empty.text and "General Medicine" not in all_empty.text
    assert not driver.state.escalated and not driver.state.transferring
    driver.send(ev.BotStartedSpeaking(utterance_id=all_empty.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=all_empty.utterance_id))

    tomorrow, = say(driver, "How about tomorrow?")
    assert tomorrow.arguments == {"date": "2026-12-13"}
    line, = driver.send(ev.ToolCompleted(tool_call_id=tomorrow.tool_call_id, name=tomorrow.name, ok=True, result={
        "count": 3,
        "slots": [
            {"slot_id": 1, "provider_name": "Dr. Ananya Rao", "specialty": "General Medicine",
             "display_time": "Sunday, December 13 at 9:30 AM"},
            {"slot_id": 2, "provider_name": "Dr. Ananya Rao", "specialty": "General Medicine",
             "display_time": "Sunday, December 13 at 10:00 AM"},
            {"slot_id": 3, "provider_name": "Dr. Meera Kulkarni", "specialty": "Orthopaedics",
             "display_time": "Sunday, December 13 at 10:30 AM"},
        ],
    }))
    assert "Dr. Ananya Rao" in line.text and "Dr. Meera Kulkarni" in line.text
    assert "9:30 AM" in line.text and "10:30 AM" in line.text
    assert driver.state.voice_turn.booking.name == "Anita Singh"
    driver.send(ev.BotStartedSpeaking(utterance_id=line.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=line.utterance_id))
    hold, = say(driver, "Dr. Meera Kulkarni, please.")
    assert hold.name == "hold_slot" and hold.arguments == {"slot_id": 3}


def test_doctor_availability_can_be_asked_without_booking_or_patient_identity():
    driver = conversation("")
    action, = driver.send(ev.FinalTranscript(text="What doctors are available today?", local_date="2026-12-12"))
    assert action.name == "check_availability" and action.arguments == {"date": "2026-12-12"}
    assert driver.state.voice_turn.booking is None
    line = availability_result(driver, action, 0, ok=False)
    assert "couldn't check appointment availability" in line.text


def test_reschedule_rejects_assent_spoken_during_readback_but_transcribed_later():
    from dataclasses import replace
    from clinic_agent.core.voice_dialogue import AppointmentToMove, Reschedule, Slot

    driver = conversation("")
    old = Slot(id=202612141010, when="Monday, December 14 at 9:30 AM", doctor="Dr. Ananya Rao")
    new = Slot(id=202612141016, when="Monday, December 14 at 11:30 AM", doctor="Dr. Ananya Rao")
    appointment = AppointmentToMove("APT-TEST", old, "2026-12-14")
    driver.state = replace(
        driver.state, reschedule=Reschedule((appointment,), appointment=appointment, slots=(new,)),
        identity_verified=True, patient_name="Synthetic Caller", verified_dob="04/21/1988",
    )
    def spoken(text):
        return driver.send(ev.FinalTranscript(text=text, local_date="2026-12-13"))

    readback, = spoken("Eleven thirty works.")
    driver.send(ev.BotStartedSpeaking(utterance_id=readback.utterance_id))
    driver.send(ev.SpeechStarted())
    driver.send(ev.BotStoppedSpeaking(utterance_id=readback.utterance_id, completed=True))
    driver.send(ev.SpeechStopped())
    delayed = spoken("Yes.")
    assert not any(isinstance(action, InvokeTool) for action in delayed)
    repeated = next(action for action in delayed if isinstance(action, Speak))
    driver.send(ev.BotStartedSpeaking(utterance_id=repeated.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=repeated.utterance_id, completed=True))
    move, = spoken("Yes.")
    assert move.name == "reschedule_appointment"


def test_english_booking_does_not_switch_to_hindi_after_a_bilingual_greeting():
    turn = VoiceTurn(today=date(2026, 12, 12), goal="name", lang="en")
    answer, reason = approved_speech("जी, आपका नाम क्या है?", turn)
    assert answer == "What name should I use for the appointment?"
    assert reason == "language_mismatch"


def test_spoken_birth_date_without_year_asks_for_the_missing_year():
    from clinic_agent.core.voice_dialogue import Booking, parse_dob_status

    today = date(2026, 12, 13)
    dob, issue = parse_dob_status("Nineteenth June.", today)
    assert not dob and issue == "missing_year"
    turn = VoiceTurn(today=today, goal="dob", booking=Booking(dob_issue=issue))
    reply, reason = approved_speech("Could you tell me your date of birth?", turn)
    assert "year" in reply and reason == "missing_birth_year_prompt"


def test_no_final_transcript_requests_repeat_without_authorizing_unplayed_readback():
    from dataclasses import replace
    from clinic_agent.core.voice_dialogue import Booking, Slot

    driver = conversation()
    slot = Slot(id=77, when="Saturday, December 12 at 9:30 AM", doctor="Dr. Ananya Rao")
    driver.state = replace(driver.state, voice_turn=replace(
        driver.state.voice_turn,
        goal="readback",
        booking=Booking(name="Synthetic Caller", dob="04/21/1988", new_patient=False,
                        reason="Follow-up", day="2026-12-12", hold_id="held",
                        selected=slot, readback_id="unplayed"),
    ))
    prompt, = driver.send(ev.SpeechNotRecognized())
    assert "say it again" in prompt.text
    driver.send(ev.BotStartedSpeaking(utterance_id=prompt.utterance_id))
    driver.send(ev.BotStoppedSpeaking(utterance_id=prompt.utterance_id))
    assert not driver.state.voice_turn.booking.ready
    assert not any(isinstance(action, InvokeTool) for action in say(driver, "Yes."))


@pytest.mark.parametrize(("said", "clock"), [
    ("Nine fifty AM works for me.", "9:50 AM"),
    ("Ten twenty-five AM.", "10:25 AM"),
    ("Nine oh five AM.", "9:05 AM"),
])
def test_asr_spelled_clock_minutes_select_the_offered_slot(said, clock):
    from clinic_agent.core.voice_dialogue import Slot, select_slot

    slot = Slot(id=4, when=f"Wednesday, December 16 at {clock}", doctor="Dr. Ananya Rao")
    assert select_slot(said, (slot,)).selected == slot


@pytest.mark.parametrize("answer", [
    "I am born on nineteenth June two thousand six.",
    "I'm born on the nineteenth of June two thousand and six.",
    "I was born nineteenth June two thousand six.",
    "My DOB is: nineteenth June two thousand six.",
    "Nineteen June two thousand six.",
])
def test_spoken_birth_date_with_intro_advances_bilingual_intake(answer):
    driver = conversation()
    say(driver, "एक आज एक appointment चाहिए था.")
    generate(driver, "अपॉइंटमेंट के लिए आपका पूरा नाम क्या है?")
    say(driver, "My name is Aman पटेल.")
    generate(driver, "कृपया अपनी जन्म तिथि बताइए?")
    say(driver, answer)
    booking = driver.state.voice_turn.booking
    assert booking.name == "Aman पटेल"
    assert booking.dob == "06/19/2006"
    assert driver.state.voice_turn.goal == "patient_status"
    asked = generate(driver, "Is this your first visit to our hospital?")
    assert "date of birth" not in asked.text
    assert "first visit" in asked.text


def test_birth_intro_does_not_fill_in_an_unsaid_year():
    from clinic_agent.core.voice_dialogue import parse_dob_status

    assert parse_dob_status("I am born on nineteenth June.", date(2026, 12, 13)) == ("", "missing_year")
