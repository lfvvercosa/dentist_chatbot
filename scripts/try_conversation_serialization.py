"""Offline concurrent conversation demo; no model/calendar network calls or chat writes.

Run from the repo root: uv run python -m scripts.try_conversation_serialization
"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event, Lock
from zoneinfo import ZoneInfo

from app.core.clinic_config import load_clinic_config
from app.core.scheduling_config import load_scheduling_config
from app.llm.client import LLMClient, LLMResult
from app.schemas.appointment import ServicePreferenceUpdate
from app.services.calendars.calendar import MockCalendarService
from app.services.conversation import ConversationService
from app.services.escalation import EscalationService
from app.services.scheduling.availability import AvailabilityService


class DemoLLM(LLMClient):
    def __init__(self, service_id):
        self.service_id = service_id
        self.received = {}
        self.entered, self.release = Event(), Event()
        self.trace_lock = Lock()

    def generate(self, system, messages):
        message = messages[-1].content
        with self.trace_lock:
            self.received[message] = (system, list(messages))
        if message == "first turn":
            self.entered.set()
            if not self.release.wait(5):
                raise RuntimeError("demo did not release the first model call")
            return LLMResult(
                text="proposed booking reply",
                model="offline",
                input_tokens=0,
                output_tokens=0,
                intent="booking",
                service_update=ServicePreferenceUpdate(action="set", service_id=self.service_id),
            )
        return LLMResult(text="offline FAQ reply", model="offline", input_tokens=0, output_tokens=0)


def main() -> None:
    clinic = load_clinic_config()
    llm = DemoLLM(clinic.services[0].id)
    calendar = MockCalendarService({dentist.id: [] for dentist in clinic.dentists})
    service = ConversationService(
        llm,
        "offline demo prompt",
        EscalationService(clinic.emergency),
        clinic,
        availability=AvailabilityService(clinic, calendar, load_scheduling_config()),
        clock=lambda: datetime(2026, 11, 20, 9, tzinfo=ZoneInfo(clinic.timezone)),
    )
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(service.handle_message, "one", "first turn")
        try:
            if not llm.entered.wait(5):
                raise RuntimeError("first model call did not start")
            second = pool.submit(service.handle_message, "one", "second turn")
            other = pool.submit(service.handle_message, "two", "independent turn")
            other.result(timeout=5)
            independent = not first.done()
        finally:
            llm.release.set()
        first_reply = first.result(timeout=5)
        second.result(timeout=5)

    second_prompt, second_messages = llm.received["second turn"]
    context = json.loads(second_prompt.rsplit("\n", 1)[1])
    lengths = [len(llm.received[message][1]) for message in ("first turn", "second turn")]
    print(f"Other conversation finished while first was waiting: {independent}")
    print(f"Same-conversation prompt history lengths: {lengths}")
    print(
        "Second turn received saved service: "
        f"{context['current_workflow_state']['service_id'] == llm.service_id}"
    )
    print(
        f"Second turn received actual preceding reply: {second_messages[-2].content == first_reply}"
    )
    print("Fictional turns only; this serialization demo uses read-only ConversationService mode.")


if __name__ == "__main__":
    main()
