"""Write-enabled mock journeys through the actual conversation workflow and HTTP/UI boundaries."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx2
import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from app.api.routes import get_conversation_service
from app.core.scheduling_config import load_scheduling_config
from app.llm.client import LLMClient, LLMError, LLMResult
from app.main import app
from app.prompts.system_prompt import build_system_prompt
from app.schemas.appointment import (
    BookingRequestUpdate,
    ConfirmationUpdate,
    DatePreference,
    DatePreferenceUpdate,
    DentistPreferenceUpdate,
    ServicePreferenceUpdate,
    SlotSelectionUpdate,
    TimePreference,
    TimePreferenceUpdate,
)
from app.services.booking.service import BookingService
from app.services.calendars.calendar import (
    CalendarError,
    CalendarWriteRejected,
    CalendarWriteUnknown,
    MockCalendarService,
)
from app.services.conversation import ConversationService
from app.services.scheduling.availability import AvailabilityService


class DecisionLLM(LLMClient):
    def __init__(self, language="en"):
        self.language = language
        self.responses = {}
        self.calls = []
        self.error = False
        self.guard = Lock()

    def decision(self, **values):
        return LLMResult(
            text="model prose must not claim booking success",
            model="offline",
            input_tokens=0,
            output_tokens=0,
            language=self.language,
            intent="booking",
            **values,
        )

    def generate(self, system, messages):
        with self.guard:
            self.calls.append((system, list(messages)))
        if self.error:
            raise LLMError("simulated model failure")
        value = self.responses.get(messages[-1].content, self.decision())
        context = json.loads(system.rsplit("\n", 1)[1])["current_workflow_state"]
        return value(context) if callable(value) else value


class ScenarioCalendar(MockCalendarService):
    def __init__(self, clinic):
        super().__init__({dentist.id: [] for dentist in clinic.dentists})
        self.creates = []
        self.busy_reads = []
        self.event_reads = []
        self.create_mode = None
        self.event_mode = None
        self.busy_error = False
        self.pause_recheck = False
        self.recheck_entered, self.release_recheck = Event(), Event()
        self.trace_guard = Lock()
        self._pause_claimed = False

    def get_busy_intervals(self, dentist_id, window):
        with self.trace_guard:
            self.busy_reads.append((dentist_id, window))
            pause = self.pause_recheck and not self._pause_claimed
            if pause:
                self._pause_claimed = True
        if self.busy_error:
            raise CalendarError("simulated busy read failure")
        intervals = super().get_busy_intervals(dentist_id, window)
        if pause:
            self.recheck_entered.set()
            assert self.release_recheck.wait(5), "test did not release the recheck"
        return intervals

    def create_event(self, *, operation_id, slot):
        self.creates.append((operation_id, slot))
        mode, self.create_mode = self.create_mode, None
        if mode == "reject":
            raise CalendarWriteRejected("rejected before submission")
        if mode == "unknown_without_event":
            raise CalendarWriteUnknown("unknown provider response")
        event = super().create_event(operation_id=operation_id, slot=slot)
        if mode == "lost_response":
            raise CalendarWriteUnknown("response lost after creation")
        if mode == "unexpected":
            raise RuntimeError("private provider payload must never be logged")
        return event

    def get_event(self, *, dentist_id, operation_id):
        self.event_reads.append((dentist_id, operation_id))
        if self.event_mode == "read_error":
            raise CalendarError("verification unavailable")
        if self.event_mode == "unexpected":
            raise RuntimeError("private provider payload must never be logged")
        if self.event_mode == "missing":
            return None
        event = super().get_event(dentist_id=dentist_id, operation_id=operation_id)
        if event is not None and self.event_mode == "wrong_id":
            return event.model_copy(update={"event_id": "different_event"})
        if event is not None and self.event_mode == "cancelled":
            return event.model_copy(update={"status": "cancelled"})
        if event is not None and self.event_mode == "mismatch":
            return event.model_copy(update={"service_id": "cleaning"})
        return event

    def occupy(self, slot):
        return super().create_event(operation_id=uuid4(), slot=slot)


@pytest.fixture
def runtime_factory(clinic_config, escalation_service):
    def make(language="en"):
        clock = [datetime(2026, 11, 19, 9, tzinfo=ZoneInfo(clinic_config.timezone))]
        llm = DecisionLLM(language)
        calendar = ScenarioCalendar(clinic_config)
        settings = load_scheduling_config()
        booking = BookingService(clinic_config, calendar, settings, clock=lambda: clock[0])
        conversation = ConversationService(
            llm,
            build_system_prompt(clinic_config),
            escalation_service,
            clinic_config,
            availability=AvailabilityService(clinic_config, calendar, settings),
            booking=booking,
            clock=lambda: clock[0],
        )
        llm.responses["preferences"] = llm.decision(
            service_update=ServicePreferenceUpdate(action="set", service_id="consultation"),
            dentist_update=DentistPreferenceUpdate(action="set", dentist_id="ana"),
            date_update=DatePreferenceUpdate(
                action="set",
                date_range=DatePreference(start_date="2026-11-20", end_date="2026-11-20"),
            ),
            time_update=TimePreferenceUpdate(
                action="set",
                preference=TimePreference(kind="window", start_time="09:00", end_time="11:00"),
            ),
        )
        llm.responses["select"] = llm.decision(
            slot_update=SlotSelectionUpdate(action="set", option_number=1)
        )

        def confirm(context):
            proposal = context["booking_proposal"]
            return llm.decision(
                confirmation_update=ConfirmationUpdate(
                    action="confirm" if proposal else "keep",
                    proposal_id=proposal["proposal_id"] if proposal else None,
                )
            )

        llm.responses["confirm"] = confirm
        llm.responses["another"] = lambda context: llm.decision(
            booking_request_update=BookingRequestUpdate(
                action="new", operation_id=context["booking_operation"]["operation_id"]
            )
        )
        llm.responses["faq"] = LLMResult(
            text="The clinic opens on Saturday.",
            model="offline",
            input_tokens=0,
            output_tokens=0,
            intent="other",
            language=language,
        )
        llm.responses["abandon"] = llm.decision(
            confirmation_update=ConfirmationUpdate(action="abandon", proposal_id=None)
        )
        return SimpleNamespace(
            conversation=conversation,
            llm=llm,
            calendar=calendar,
            clock=clock,
            booking=booking,
        )

    return make


def pending(runtime, conversation_id="one", preferences="preferences"):
    runtime.conversation.handle_message(conversation_id, preferences)
    runtime.conversation.handle_message(conversation_id, "select")
    state = runtime.conversation._states[conversation_id]
    assert state.stage == "awaiting_confirmation" and state.booking_operation is None
    return state


@pytest.mark.parametrize("language", ["pt", "en"])
def test_chat_books_and_verifies_then_returns_same_result_without_another_event(
    runtime_factory, language
):
    r = runtime_factory(language)
    state = pending(r)
    selected = state.selected_slot
    reply = r.conversation.handle_message("one", "confirm")
    operation = state.booking_operation
    assert state.stage == "booked" and operation.status == "verified"
    assert operation.proposal.slot == selected and operation.reference in reply
    assert ("confirmado e verificado" if language == "pt" else "confirmed and verified") in reply
    assert ("demonstração" if language == "pt" else "demo calendar") in reply
    assert (
        selected.interval.start.astimezone(ZoneInfo("America/Sao_Paulo")).isoformat(sep=" ")
        in reply
    )
    assert state.messages[-1].content == reply and "model prose" not in reply
    counts = (len(r.calendar.creates), len(r.calendar.busy_reads), len(r.calendar.event_reads))
    assert counts == (1, 2, 1)
    assert r.conversation.handle_message("one", "confirm") == reply
    assert counts == (
        len(r.calendar.creates),
        len(r.calendar.busy_reads),
        len(r.calendar.event_reads),
    )
    assert state.booking_operation == operation


def test_faq_preserves_verified_result_and_exposes_actual_operation_in_model_context(
    runtime_factory,
):
    r = runtime_factory()
    state = pending(r)
    r.conversation.handle_message("one", "confirm")
    before = state.model_copy(deep=True)
    assert r.conversation.handle_message("one", "faq") == "The clinic opens on Saturday."
    context = json.loads(r.llm.calls[-1][0].rsplit("\n", 1)[1])
    assert context["calendar"] == {"mode": "mock", "booking_enabled": True}
    assert context["current_workflow_state"][
        "booking_operation"
    ] == before.booking_operation.model_dump(mode="json")
    assert state.booking_operation == before.booking_operation and state.stage == "booked"
    assert len(r.calendar.creates) == len(r.calendar.event_reads) == 1


@pytest.mark.parametrize(
    "case",
    ["bare_yes", "same_turn", "correction", "faq_consent", "decline", "abandon", "urgent", "stale"],
)
def test_guards_prevent_unapproved_chat_writes(runtime_factory, case):
    r = runtime_factory()
    r.conversation.handle_message("one", "preferences")
    if case != "same_turn" and case != "bare_yes":
        r.conversation.handle_message("one", "select")
    state = r.conversation._states["one"]
    reference = state.booking_proposal.proposal_id if state.booking_proposal else uuid4()
    values = {}
    if case == "same_turn":
        values["slot_update"] = SlotSelectionUpdate(action="set", option_number=1)
        values["confirmation_update"] = ConfirmationUpdate(action="confirm", proposal_id=reference)
    elif case == "correction":
        values["time_update"] = TimePreferenceUpdate(
            action="set",
            preference=TimePreference(kind="window", start_time="14:07", end_time="14:07"),
        )
        values["confirmation_update"] = ConfirmationUpdate(action="confirm", proposal_id=reference)
    elif case == "decline":
        values["confirmation_update"] = ConfirmationUpdate(action="decline", proposal_id=reference)
    elif case == "abandon":
        values["confirmation_update"] = ConfirmationUpdate(action="abandon", proposal_id=None)
    elif case == "urgent":
        values["escalation"] = "emergency"
        values["confirmation_update"] = ConfirmationUpdate(action="confirm", proposal_id=reference)
    elif case == "stale":
        values["confirmation_update"] = ConfirmationUpdate(action="confirm", proposal_id=uuid4())
    elif case == "faq_consent":
        values["confirmation_update"] = ConfirmationUpdate(action="confirm", proposal_id=reference)
    response = r.llm.decision(**values)
    if case == "faq_consent":
        response = LLMResult(**{**response.__dict__, "intent": "other"})
    r.llm.responses["guard"] = response
    r.conversation.handle_message("one", "guard")
    assert r.calendar.creates == [] and state.booking_operation is None


def test_slot_taken_after_offer_gets_fresh_options_and_requires_new_confirmation(runtime_factory):
    r = runtime_factory()
    state = pending(r)
    old = state.booking_proposal
    r.calendar.occupy(state.selected_slot)
    reply = r.conversation.handle_message("one", "confirm")
    assert "no longer available or valid" in reply
    assert state.stage == "offering_slots" and state.booking_proposal is None
    assert state.booking_operation.status == "failed"
    assert all(not slot.interval.overlaps(old.slot.interval) for slot in state.candidate_slots)
    assert r.calendar.creates == []
    r.conversation.handle_message("one", "confirm")
    assert r.calendar.creates == []
    r.conversation.handle_message("one", "select")
    assert state.booking_proposal.proposal_id != old.proposal_id
    r.conversation.handle_message("one", "confirm")
    assert state.booking_operation.status == "verified" and len(r.calendar.creates) == 1


@pytest.mark.parametrize("mode", ["reject", "busy_error"])
def test_definite_failures_clear_old_approval_and_never_blindly_retry(runtime_factory, mode):
    r = runtime_factory()
    state = pending(r)
    if mode == "reject":
        r.calendar.create_mode = "reject"
    else:
        r.calendar.busy_error = True
    reply = r.conversation.handle_message("one", "confirm")
    first_id = state.booking_operation.operation_id
    assert state.booking_operation.status == "failed" and state.booking_proposal is None
    assert "No new event was created" in reply and state.stage == "collecting_preferences"
    attempted = len(r.calendar.creates)
    r.calendar.busy_error = False
    r.conversation.handle_message("one", "confirm")
    assert len(r.calendar.creates) == attempted
    r.conversation.handle_message("one", "select")
    r.conversation.handle_message("one", "confirm")
    assert state.booking_operation.status == "verified"
    assert state.booking_operation.operation_id != first_id


def test_lost_creation_response_is_reconciled_before_reporting_success(runtime_factory):
    r = runtime_factory()
    state = pending(r)
    r.calendar.create_mode = "lost_response"
    reply = r.conversation.handle_message("one", "confirm")
    assert "confirmed and verified" in reply and state.stage == "booked"
    assert len(r.calendar.creates) == len(r.calendar.event_reads) == 1


@pytest.mark.parametrize("mode", ["read_error", "missing", "mismatch", "cancelled", "wrong_id"])
def test_unverified_event_blocks_replacement_until_original_is_recovered(runtime_factory, mode):
    r = runtime_factory()
    state = pending(r)
    original = state.booking_proposal
    r.calendar.event_mode = mode
    reply = r.conversation.handle_message("one", "confirm")
    operation = state.booking_operation
    assert state.stage == "booking_unknown" and "still unverified" in reply
    assert "confirmed and verified" not in reply and state.messages[-1].content == reply
    r.conversation.handle_message("one", "abandon")
    assert state.booking_operation == operation and state.stage == "chatting"
    r.conversation.handle_message("one", "another")
    assert state.booking_operation == operation and len(r.calendar.creates) == 1
    r.calendar.event_mode = None
    r.conversation.handle_message("one", "repeat")
    assert state.booking_operation.status == "verified"
    assert state.booking_operation.proposal == original
    assert state.booking_operation.operation_id == operation.operation_id
    assert len(r.calendar.creates) == 1


def test_lost_creation_response_and_failed_read_back_recover_without_known_event_id(
    runtime_factory,
):
    r = runtime_factory()
    state = pending(r)
    r.calendar.create_mode = "lost_response"
    r.calendar.event_mode = "read_error"
    r.conversation.handle_message("one", "confirm")
    operation = state.booking_operation
    assert state.stage == "booking_unknown" and operation.event_id is None
    r.calendar.event_mode = None
    reply = r.conversation.handle_message("one", "repeat")
    assert state.stage == "booked" and operation.reference in reply
    assert state.booking_operation.event_id is not None
    assert state.booking_operation.operation_id == operation.operation_id
    assert len(r.calendar.creates) == 1


def test_unknown_creation_with_missing_read_back_does_not_create_a_replacement(runtime_factory):
    r = runtime_factory()
    state = pending(r)
    r.calendar.create_mode = "unknown_without_event"
    r.conversation.handle_message("one", "confirm")
    for message in ("repeat", "another", "preferences", "confirm"):
        reply = r.conversation.handle_message("one", message)
        assert "still unverified" in reply
    assert state.booking_operation.status == "unknown" and len(r.calendar.creates) == 1


@pytest.mark.parametrize("where", ["create", "verification"])
def test_unexpected_errors_after_write_are_honest_and_recover_without_duplicates(
    runtime_factory, caplog, where
):
    r = runtime_factory()
    state = pending(r)
    if where == "create":
        r.calendar.create_mode = "unexpected"
    else:
        r.calendar.event_mode = "unexpected"
    reply = r.conversation.handle_message("one", "confirm")
    assert "still unverified" in reply and state.booking_operation.status == "unknown"
    assert "private provider payload" not in caplog.text
    r.calendar.event_mode = None
    reply = r.conversation.handle_message("one", "repeat")
    assert "confirmed and verified" in reply and len(r.calendar.creates) == 1


def test_explicit_new_request_archives_verified_booking_and_requires_all_new_steps(runtime_factory):
    r = runtime_factory()
    state = pending(r)
    r.conversation.handle_message("one", "confirm")
    original = state.booking_operation
    reply = r.conversation.handle_message("one", "another")
    assert state.booking_operation is None and state.completed_bookings == [original]
    assert state.stage == "collecting_preferences" and state.service_id is None
    assert "Which service" in reply and len(r.calendar.creates) == 1
    r.conversation.handle_message("one", "preferences")
    assert all(
        not item.interval.overlaps(original.proposal.slot.interval)
        for item in state.candidate_slots
    )
    r.conversation.handle_message("one", "select")
    r.conversation.handle_message("one", "confirm")
    assert state.stage == "booked" and state.booking_operation.operation_id != original.operation_id
    assert state.completed_bookings == [original] and len(r.calendar.creates) == 2
    r.conversation.handle_message("one", "repeat")
    assert len(r.calendar.creates) == 2


@pytest.mark.parametrize("language", ["pt", "en"])
def test_abandoning_later_draft_retains_and_acknowledges_earlier_verified_booking(
    runtime_factory, language
):
    r = runtime_factory(language)
    state = pending(r)
    r.conversation.handle_message("one", "confirm")
    operation = state.booking_operation
    r.conversation.handle_message("one", "another")
    reply = r.conversation.handle_message("one", "abandon")
    assert state.completed_bookings == [operation] and state.booking_operation is None
    assert (
        "não foram cancelados" in reply if language == "pt" else "have not been cancelled" in reply
    )
    assert len(r.calendar.creates) == 1


@pytest.mark.parametrize(
    "case", ["wrong_id", "consent", "selection", "other", "escalation", "invalid_preferences"]
)
def test_new_request_is_bound_to_verified_operation_and_validated_before_archiving(
    runtime_factory, case
):
    r = runtime_factory()
    state = pending(r)
    r.conversation.handle_message("one", "confirm")
    original = state.booking_operation
    values = {
        "booking_request_update": BookingRequestUpdate(
            action="new", operation_id=uuid4() if case == "wrong_id" else original.operation_id
        )
    }
    if case == "consent":
        values["confirmation_update"] = ConfirmationUpdate(
            action="confirm", proposal_id=original.proposal.proposal_id
        )
    elif case == "selection":
        values["slot_update"] = SlotSelectionUpdate(action="set", option_number=1)
    elif case == "escalation":
        values["escalation"] = "emergency"
    elif case == "invalid_preferences":
        values["service_update"] = ServicePreferenceUpdate(action="set", service_id="unknown")
    response = r.llm.decision(**values)
    if case == "other":
        response = LLMResult(**{**response.__dict__, "intent": "other"})
    r.llm.responses["invalid_new"] = response
    before = state.model_copy(deep=True)
    if case == "invalid_preferences":
        reply = r.conversation.handle_message("one", "invalid_new")
        assert "could not interpret" in reply
        assert state == before
    else:
        r.conversation.handle_message("one", "invalid_new")
    assert state.booking_operation == original and state.completed_bookings == []
    assert len(r.calendar.creates) == 1


def test_later_model_failure_returns_recorded_result_without_accepting_failed_turn(
    runtime_factory, caplog
):
    r = runtime_factory()
    state = pending(r)
    r.conversation.handle_message("one", "confirm")
    before = state.model_copy(deep=True)
    r.llm.language = "pt"
    r.conversation.handle_message("two", "another conversation")
    r.llm.error = True
    reply = r.conversation.handle_message("one", "uninterpretable retry")
    assert "could not interpret" in reply and "confirmed and verified" in reply
    assert state == before and len(r.calendar.creates) == 1
    [line] = [
        record.message for record in caplog.records if record.name == "app.services.conversation"
    ]
    assert "outcome=fallback" in line and "reason=model_error" in line
    assert "nodes=interpret_and_triage calendar_mode=mock" in line
    assert "booking_action=none booking_outcome=not_attempted" in line
    assert "uninterpretable retry" not in line and state.booking_operation.reference not in line
    for conversation_id, language in [("one", "en"), ("two", "pt")]:
        snapshot = r.conversation._graph.get_state({"configurable": {"thread_id": conversation_id}})
        assert snapshot.values == {"language": language}
        assert snapshot.next == ()


@pytest.mark.parametrize("same_conversation", [True, False])
def test_concurrent_confirmations_do_not_duplicate_or_overlap_bookings(
    runtime_factory, same_conversation
):
    r = runtime_factory()
    first_state = pending(r)
    second_id = "one" if same_conversation else "two"
    if not same_conversation:
        pending(r, second_id)
    r.calendar.pause_recheck = True
    second_started = Event()

    def second_request():
        second_started.set()
        return r.conversation.handle_message(second_id, "confirm")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(r.conversation.handle_message, "one", "confirm")
        try:
            assert r.calendar.recheck_entered.wait(5)
            second = pool.submit(second_request)
            assert second_started.wait(5)
        finally:
            r.calendar.release_recheck.set()
        first_reply, second_reply = first.result(timeout=5), second.result(timeout=5)
    assert "confirmed and verified" in first_reply
    assert len(r.calendar.creates) == 1
    if same_conversation:
        assert second_reply == first_reply
        contexts = [
            json.loads(system.rsplit("\n", 1)[1])["current_workflow_state"]
            for system, messages in r.llm.calls
            if messages[-1].content == "confirm"
        ]
        assert contexts[0]["stage"] == "awaiting_confirmation" and contexts[1]["stage"] == "booked"
        assert contexts[1]["booking_operation"]["status"] == "verified"
    else:
        other = r.conversation._states[second_id]
        assert "no longer available or valid" in second_reply
        assert other.booking_operation.status == "failed" and other.booking_proposal is None
        assert first_state.booking_operation.status == "verified"


def test_concurrent_different_dentists_can_finish_independently(runtime_factory):
    r = runtime_factory()
    pending(r)
    r.llm.responses["bruno_preferences"] = replace(
        r.llm.responses["preferences"],
        dentist_update=DentistPreferenceUpdate(action="set", dentist_id="bruno"),
    )
    pending(r, "two", "bruno_preferences")
    r.calendar.pause_recheck = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(r.conversation.handle_message, "one", "confirm")
        try:
            assert r.calendar.recheck_entered.wait(5)
            second = pool.submit(r.conversation.handle_message, "two", "confirm")
            assert "confirmed and verified" in second.result(timeout=5)
            assert not first.done()
        finally:
            r.calendar.release_recheck.set()
        assert "confirmed and verified" in first.result(timeout=5)
    assert len(r.calendar.creates) == 2
    assert {slot.dentist_id for _, slot in r.calendar.creates} == {"ana", "bruno"}


def test_expiry_during_model_call_rechecks_clock_and_offers_fresh_slots(runtime_factory):
    r = runtime_factory()
    state = pending(r)
    original = state.booking_proposal

    def delayed_confirmation(context):
        r.clock[0] = original.slot.interval.start
        return r.llm.decision(
            confirmation_update=ConfirmationUpdate(
                action="confirm", proposal_id=context["booking_proposal"]["proposal_id"]
            )
        )

    r.llm.responses["delayed"] = delayed_confirmation
    reply = r.conversation.handle_message("one", "delayed")
    assert "no longer available or valid" in reply and r.calendar.creates == []
    assert state.booking_proposal is None and state.stage == "offering_slots"
    assert all(slot.interval.start > r.clock[0] for slot in state.candidate_slots)


def test_stale_new_request_reference_cannot_reset_a_later_verified_booking(runtime_factory):
    r = runtime_factory()
    state = pending(r)
    r.conversation.handle_message("one", "confirm")
    original = state.booking_operation
    r.conversation.handle_message("one", "another")
    r.conversation.handle_message("one", "preferences")
    r.conversation.handle_message("one", "select")
    r.conversation.handle_message("one", "confirm")
    current = state.booking_operation
    r.llm.responses["stale_new"] = r.llm.decision(
        booking_request_update=BookingRequestUpdate(
            action="new", operation_id=original.operation_id
        )
    )
    reply = r.conversation.handle_message("one", "stale_new")
    assert current.reference in reply and state.booking_operation == current
    assert state.completed_bookings == [original] and len(r.calendar.creates) == 2


def test_mixed_clinic_answer_is_preserved_once_before_verified_result(runtime_factory):
    r = runtime_factory()
    pending(r)
    confirm = r.llm.responses["confirm"]
    r.llm.responses["mixed"] = lambda context: replace(
        confirm(context), booking_answer="Prices are not listed; please contact the clinic."
    )
    reply = r.conversation.handle_message("one", "mixed")
    assert reply.startswith("Prices are not listed") and reply.count("Prices are not listed") == 1
    assert "confirmed and verified" in reply


@contextmanager
def offline_api(service):
    previous = app.dependency_overrides.get(get_conversation_service)
    app.dependency_overrides[get_conversation_service] = lambda: service
    client = TestClient(app)
    try:
        yield client
    finally:
        client.close()
        if previous is None:
            app.dependency_overrides.pop(get_conversation_service, None)
        else:
            app.dependency_overrides[get_conversation_service] = previous


def test_real_adapter_and_http_replay_after_lost_reply_keeps_one_event():
    from scripts.try_chat_booking import build_demo

    service, calendar, sdk = build_demo()
    with offline_api(service) as client:
        for message in ("preferences", "select", "confirm"):
            response = client.post(
                "/chat", json={"conversation_id": "api-demo", "message": message}
            )
            assert response.status_code == 200
            assert set(response.json()) == {"conversation_id", "reply"}
        operation = service._states["api-demo"].booking_operation
        # Discard the first response as if its HTTP delivery were lost, then repeat consent.
        retry = client.post("/chat", json={"conversation_id": "api-demo", "message": "confirm"})
        assert (
            operation.reference in retry.json()["reply"]
            and "confirmed and verified" in retry.json()["reply"]
        )
    assert calendar.creates == 1 and len(sdk.calls) == 4
    assert (
        "booking_request_update" in sdk.calls[-1]["output_config"]["format"]["schema"]["required"]
    )


def test_streamlit_real_adapter_http_and_mock_booking_recover_from_lost_http_reply(monkeypatch):
    from scripts.try_chat_booking import build_demo

    service, calendar, _ = build_demo()
    lost_once = False
    with offline_api(service) as client:

        def post(url, json, timeout):
            nonlocal lost_once
            response = client.post("/chat", json=json)
            if json["message"] == "confirm" and not lost_once:
                lost_once = True
                raise httpx2.ReadTimeout(
                    "simulated lost HTTP response", request=httpx2.Request("POST", url)
                )
            return httpx2.Response(
                response.status_code, json=response.json(), request=httpx2.Request("POST", url)
            )

        monkeypatch.setattr(httpx2, "post", post)
        app_path = str(Path(__file__).parents[1] / "frontend" / "streamlit_app.py")
        ui = AppTest.from_file(app_path).run()
        for message in ("preferences", "select", "confirm"):
            ui.chat_input[0].set_value(message).run()
        assert ui.error and calendar.creates == 1
        state = service._states[ui.session_state.conversation_id]
        operation = state.booking_operation
        assert operation.status == "verified"
        ui.chat_input[0].set_value("confirm").run()
        assert not ui.exception and not ui.error
        assert "confirmed and verified" in ui.chat_message[-1].markdown[0].value
        assert operation.reference in ui.chat_message[-1].markdown[0].value
        assert calendar.creates == 1 and state.booking_operation == operation


def test_offline_http_adapter_demo_completes_two_bookings_and_unknown_recovery(capsys):
    from scripts.try_chat_booking import main

    main()
    output = capsys.readouterr().out
    assert "confirm: stage=booked; creates=1" in output
    assert "confirm: stage=booking_unknown; creates=2" in output
    assert "recover: stage=booked; creates=2" in output
    assert "Verified demo appointments: 2" in output
    assert "Scripted SDK calls: 10; network calls: 0" in output
