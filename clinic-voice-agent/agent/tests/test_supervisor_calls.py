from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from clinic_agent.core import events as ev
from clinic_agent.supervisor import LiveCall, snapshot_name_labels


def test_supervisor_snapshot_adds_latin_labels_without_changing_saved_names():
    name = "Aman पटेल"
    snapshot = {
        "visits": [{"patient": name, "doctor": "Dr. Ananya Rao"}],
        "patients": [{"display_name": name}],
        "directory": {"doctors": [{"doctor": "ಮೀರಾ"}]},
    }

    assert snapshot_name_labels(snapshot) == {name: "Aman Patel", "ಮೀರಾ": "Miiraa"}
    assert snapshot["visits"][0]["patient"] == snapshot["patients"][0]["display_name"] == name


def test_monitor_summary_updates_without_archiving_patient_or_transcript():
    desk = SimpleNamespace(save=Mock(), notify=Mock())
    call = LiveCall(desk, "synthetic")
    call.observe(ev.FinalTranscript(text="caller text stays local"))
    assert call.phase == "thinking"
    assert call.summary_code == "working"
    call.observe(ev.ToolCompleted(name="verify_identity", ok=True, result={"name": "Fictional Person"}))
    assert call.view()["patient_name"] == "Fictional Person"
    assert "Fictional Person" not in str(call.record())
    assert "caller text stays local" not in str(call.record())
    call.observe(ev.ToolCompleted(name="confirm_booking", ok=True))
    assert call.summary_code == "booking_confirmed"


@pytest.mark.asyncio
async def test_emergency_priority_survives_exclusive_takeover_and_release():
    desk = SimpleNamespace(save=Mock(), notify=Mock())
    call = LiveCall(desk, "synthetic")
    call.set_staff = AsyncMock()
    staff, other = Mock(), Mock()
    call.escalate(emergency=True)
    call.waiting()
    await call.take_over(staff)
    assert call.phase == "staff_connected"
    assert call.priority == 2 and call.acknowledged
    with pytest.raises(ValueError, match="already speaking"):
        await call.take_over(other)
    await call.release(staff)
    assert (call.phase, call.priority) == ("waiting_for_staff", 2)
    call.end()
    call.observe(ev.BotStartedSpeaking())
    assert call.phase == "ended"
