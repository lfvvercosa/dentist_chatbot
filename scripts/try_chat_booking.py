"""Offline HTTP -> real Claude adapter -> guarded mock booking, with scripted SDK decisions.

Run: uv run python -m scripts.try_chat_booking
No credentials, network, live LLM interpretation, or real calendars are used.
"""

import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.api.routes import get_conversation_service
from app.core.clinic_config import load_clinic_config
from app.core.scheduling_config import load_scheduling_config
from app.llm.claude import ClaudeClient
from app.main import app
from app.prompts.system_prompt import build_system_prompt
from app.schemas.assistant import AssistantDecision
from app.services.booking.service import BookingService
from app.services.calendars.calendar import CalendarError, MockCalendarService
from app.services.conversation import ConversationService
from app.services.escalation import EscalationService
from app.services.scheduling.availability import AvailabilityService


def decision(**updates) -> AssistantDecision:
    values = {
        "reply": "Scripted interpretation; Python renders scheduling outcomes.",
        "escalation": "none",
        "language": "en",
        "intent": "booking",
        "service_update": {"action": "keep", "service_id": None},
        "dentist_update": {"action": "keep", "dentist_id": None},
        "date_update": {"action": "keep", "date_range": None},
        "time_update": {"action": "keep", "preference": None},
        "slot_update": {"action": "keep", "option_number": None},
        "confirmation_update": {"action": "keep", "proposal_id": None},
        "booking_request_update": {"action": "keep", "operation_id": None},
        "booking_answer": None,
    }
    return AssistantDecision.model_validate(values | updates)


class ScriptedSDK:
    def __init__(self, interpret):
        self.interpret = interpret
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.calls.append(request)
        result = self.interpret(request)
        return SimpleNamespace(
            stop_reason="end_turn",
            model="offline-scripted-sdk",
            content=[SimpleNamespace(type="text", text=result.model_dump_json())],
            usage=SimpleNamespace(input_tokens=0, output_tokens=0),
        )


class DemoCalendar(MockCalendarService):
    def __init__(self, clinic):
        super().__init__({dentist.id: [] for dentist in clinic.dentists})
        self.creates = 0
        self.fail_verification = False

    def create_event(self, *, operation_id, slot):
        self.creates += 1
        return super().create_event(operation_id=operation_id, slot=slot)

    def get_event(self, *, dentist_id, operation_id):
        if self.fail_verification:
            raise CalendarError("forced offline verification failure")
        return super().get_event(dentist_id=dentist_id, operation_id=operation_id)


def build_demo():
    clinic = load_clinic_config()
    settings = load_scheduling_config()
    calendar = DemoCalendar(clinic)
    now = datetime(2026, 11, 19, 9, tzinfo=ZoneInfo(clinic.timezone))

    def interpret(request):
        context = json.loads(request["system"].rsplit("\n", 1)[1])["current_workflow_state"]
        message = request["messages"][-1]["content"]
        if message in ("preferences", "afternoon"):
            return decision(
                service_update={"action": "set", "service_id": clinic.services[0].id},
                dentist_update={"action": "set", "dentist_id": clinic.services[0].dentist_ids[0]},
                date_update={
                    "action": "set",
                    "date_range": {"start_date": "2026-11-20", "end_date": "2026-11-20"},
                },
                time_update={
                    "action": "set",
                    "preference": {
                        "kind": "morning" if message == "preferences" else "afternoon",
                        "start_time": None,
                        "end_time": None,
                    },
                },
            )
        if message == "select":
            return decision(slot_update={"action": "set", "option_number": 1})
        if message == "confirm" and context["booking_proposal"] is not None:
            return decision(
                confirmation_update={
                    "action": "confirm",
                    "proposal_id": context["booking_proposal"]["proposal_id"],
                }
            )
        if message == "another":
            return decision(
                booking_request_update={
                    "action": "new",
                    "operation_id": context["booking_operation"]["operation_id"],
                }
            )
        return decision()

    sdk = ScriptedSDK(interpret)
    client = ClaudeClient(sdk, model="offline", effort="low", max_tokens=1000)
    service = ConversationService(
        client,
        build_system_prompt(clinic),
        EscalationService(clinic.emergency),
        clinic,
        availability=AvailabilityService(clinic, calendar, settings),
        booking=BookingService(clinic, calendar, settings, clock=lambda: now),
        clock=lambda: now,
    )
    return service, calendar, sdk


def main() -> None:
    service, calendar, sdk = build_demo()
    previous = app.dependency_overrides.get(get_conversation_service)
    app.dependency_overrides[get_conversation_service] = lambda: service
    client = TestClient(app)  # No lifespan: use the explicitly injected offline service.
    try:
        for message in (
            "preferences",
            "select",
            "confirm",
            "repeat",
            "another",
            "afternoon",
            "select",
            "confirm",
            "repeat",
            "recover",
        ):
            if message == "confirm" and calendar.creates == 1:
                calendar.fail_verification = True
            if message == "recover":
                calendar.fail_verification = False
            response = client.post(
                "/chat", json={"conversation_id": "offline-demo", "message": message}
            )
            response.raise_for_status()
            state = service._states["offline-demo"]
            print(f"{message}: stage={state.stage}; creates={calendar.creates}")
            assert state.messages[-1].content == response.json()["reply"]
        state = service._states["offline-demo"]
        assert state.booking_operation.status == "verified"
        assert len(state.completed_bookings) == 1 and calendar.creates == 2
        print(f"Verified demo appointments: {len(state.completed_bookings) + 1}")
        print(f"Scripted SDK calls: {len(sdk.calls)}; network calls: 0")
    finally:
        client.close()
        if previous is None:
            app.dependency_overrides.pop(get_conversation_service, None)
        else:
            app.dependency_overrides[get_conversation_service] = previous


if __name__ == "__main__":
    main()
