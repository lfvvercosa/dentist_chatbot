"""Calendar operations survive conversation draft changes and block replacement writes."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.scheduling_config import load_scheduling_config
from app.llm.client import LLMError
from app.schemas.appointment import (
    BookingProposal,
    ConfirmationUpdate,
    DentistPreference,
    DentistPreferenceUpdate,
    ServicePreferenceUpdate,
    SlotSelectionUpdate,
    TimePreference,
    TimePreferenceUpdate,
)
from app.schemas.booking import BookingOperation
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingService
from app.services.calendars.calendar import (
    CalendarError,
    CalendarWriteRejected,
    CalendarWriteUnknown,
    MockCalendarService,
)
from app.services.conversation import _apply_state
from app.services.scheduling.confirmation import clear_booking


@pytest.fixture
def context(pending, fake_llm, clinic_config, monkeypatch):
    conversation, calendar, clock = pending
    state = conversation._states["one"]
    fake_llm.slot_update = None
    fake_llm.confirmation_update = ConfirmationUpdate(
        action="confirm", proposal_id=state.booking_proposal.proposal_id
    )
    conversation.handle_message("one", "Approve those exact details")
    fake_llm.confirmation_update = None
    trace = SimpleNamespace(
        creates=[], reads=[], read_error=False, missing=False, create_error=None
    )
    create, read = calendar.create_event, calendar.get_event

    def create_event(*, operation_id, slot):
        # The canonical conversation owns its reference before the provider is called.
        assert state.booking_operation is not None
        assert state.booking_operation.operation_id == operation_id
        assert state.booking_operation.status == "in_progress"
        trace.creates.append((operation_id, slot))
        if trace.create_error == "reject":
            raise CalendarWriteRejected("simulated first write rejection")
        event = create(operation_id=operation_id, slot=slot)
        if trace.create_error == "unknown":
            raise CalendarWriteUnknown("simulated lost response")
        if trace.create_error == "unexpected":
            raise RuntimeError("simulated exception after creation")
        return event

    def get_event(*, dentist_id, operation_id):
        trace.reads.append((dentist_id, operation_id))
        if trace.read_error:
            raise CalendarError("simulated read-back failure")
        if trace.missing:
            return None
        return read(dentist_id=dentist_id, operation_id=operation_id)

    monkeypatch.setattr(calendar, "create_event", create_event)
    monkeypatch.setattr(calendar, "get_event", get_event)
    booking = BookingService(
        clinic_config, calendar, load_scheduling_config(), clock=lambda: clock[0]
    )
    return SimpleNamespace(
        conversation=conversation,
        calendar=calendar,
        clock=clock,
        state=state,
        llm=fake_llm,
        booking=booking,
        trace=trace,
    )


def test_operation_is_bound_before_busy_read_and_retained_after_verification(context, monkeypatch):
    c = context
    original_read = c.calendar.get_busy_intervals
    snapshots = []

    def read_busy(dentist_id, window):
        operation = c.state.booking_operation
        assert operation is not None and operation.status == "in_progress"
        snapshots.append(operation)
        return original_read(dentist_id, window)

    monkeypatch.setattr(c.calendar, "get_busy_intervals", read_busy)
    before = c.state.model_dump()
    result = c.booking.execute(c.state)
    assert result.outcome == "verified" and c.state.booking_operation == result.operation
    assert snapshots[0].operation_id == result.operation.operation_id
    assert snapshots[0].proposal == c.state.booking_proposal
    before["booking_operation"] = result.operation.model_dump()
    assert c.state.model_dump() == before


def test_stale_workflow_draft_cannot_erase_or_downgrade_operation(context):
    c = context
    stale = c.state.model_copy(deep=True)
    assert stale.booking_operation is None
    verified = c.booking.execute(c.state).operation
    _apply_state(c.state, stale)
    assert c.state.booking_operation == verified
    unknown_snapshot = stale.model_copy(
        update={"booking_operation": verified.model_copy(update={"status": "unknown"})}
    )
    _apply_state(c.state, unknown_snapshot)
    assert c.state.booking_operation == verified


@pytest.mark.parametrize(
    "action", ["faq", "correction", "reselection", "decline", "abandon", "escalation"]
)
def test_normal_chat_turns_preserve_bound_operation_while_changing_only_the_draft(context, action):
    c = context
    c.trace.read_error = True
    operation = c.booking.execute(c.state).operation
    assert operation.status == "unknown"
    old_proposal = c.state.booking_proposal
    if action == "faq":
        c.llm.intent = "other"
    elif action == "correction":
        c.llm.time_update = TimePreferenceUpdate(
            action="set",
            preference=TimePreference(kind="window", start_time="14:07", end_time="14:07"),
        )
    elif action == "reselection":
        c.llm.slot_update = SlotSelectionUpdate(action="set", option_number=1)
    elif action in ("decline", "abandon"):
        c.llm.confirmation_update = ConfirmationUpdate(
            action=action, proposal_id=old_proposal.proposal_id if action == "decline" else None
        )
    else:
        c.llm.escalation = "emergency"
    c.conversation.handle_message("one", "Fictional follow-up")
    assert c.state.booking_operation == operation
    assert len(c.trace.creates) == 1
    if action in ("decline", "abandon", "escalation"):
        assert c.state.stage == "chatting" and c.state.booking_proposal is None
    elif action in ("correction", "reselection"):
        assert c.state.booking_proposal == old_proposal  # unresolved attempts block replacement


@pytest.mark.parametrize("failure", ["provider", "validation"])
def test_rejected_turn_cannot_discard_prior_operation(context, failure):
    c = context
    c.trace.read_error = True
    c.booking.execute(c.state)
    before = c.state.model_copy(deep=True)
    if failure == "provider":
        c.llm.error = LLMError("simulated provider failure")
    else:
        c.llm.service_update = ServicePreferenceUpdate(action="set", service_id="cleaning")
        c.llm.dentist_update = DentistPreferenceUpdate(action="set", dentist_id="unknown")
    if failure == "provider":
        with pytest.raises(LLMError):
            c.conversation.handle_message("one", "Fictional rejected follow-up")
        assert c.state == before
    else:
        # While unresolved, even proposed corrections are ignored in favor of status/recovery.
        c.conversation.handle_message("one", "Fictional rejected follow-up")
        assert c.state.booking_operation == before.booking_operation
        assert c.state.service_id == before.service_id
        assert c.state.messages[:-2] == before.messages


@pytest.mark.parametrize("read_failure", ["read_error", "missing"])
def test_unknown_operation_survives_withdrawal_and_replacement_draft_and_reconciles_original(
    context,
    read_failure,
):
    c = context
    approved_snapshot = c.state.model_copy(deep=True)
    setattr(c.trace, read_failure, True)
    original = c.booking.execute(c.state).operation
    _apply_state(c.state, clear_booking(c.state))
    assert c.state.booking_proposal is None and c.state.booking_operation == original
    # A new revision for another dentist cannot escape the earlier uncertain attempt.
    slot = original.proposal.slot.model_copy(update={"dentist_id": "bruno"})
    replacement = approved_snapshot.model_copy(
        update={
            "stage": "ready_to_book",
            "service_id": slot.service_id,
            "dentist_preference": DentistPreference(kind="specific", dentist_id="bruno"),
            "selected_slot": slot,
            "candidate_slots": [slot],
            "booking_proposal": BookingProposal(slot=slot),
        }
    )
    _apply_state(c.state, replacement)
    blocked = c.booking.execute(c.state)
    assert blocked.outcome == "unknown" and blocked.operation == original
    assert c.trace.reads[-1] == ("ana", original.operation_id)
    assert len(c.trace.creates) == 1
    setattr(c.trace, read_failure, False)
    verified = c.booking.execute(c.state)
    assert verified.outcome == "verified"
    assert verified.operation.operation_id == original.operation_id
    assert verified.operation.proposal == original.proposal
    assert c.state.booking_proposal == replacement.booking_proposal
    assert len(c.trace.creates) == 1


def test_verified_binding_survives_withdrawal_and_prevents_implicit_new_booking(context):
    c = context
    first = c.booking.execute(c.state)
    _apply_state(c.state, clear_booking(c.state))
    counts = (len(c.trace.creates), len(c.trace.reads), c.calendar.reads)
    repeated = c.booking.execute(c.state)
    assert repeated == first and c.state.stage == "chatting"
    assert counts == (len(c.trace.creates), len(c.trace.reads), c.calendar.reads)
    assert c.state.booking_operation == first.operation


def test_failed_operation_allows_fresh_approved_revision_but_not_same_revision(context):
    c = context
    c.trace.create_error = "reject"
    failed = c.booking.execute(c.state)
    assert failed.outcome == "failed" and c.state.booking_operation == failed.operation
    c.trace.create_error = None
    assert c.booking.execute(c.state) == failed
    new_proposal = BookingProposal(slot=c.state.selected_slot)
    c.state.booking_proposal = new_proposal
    verified = c.booking.execute(c.state)
    assert verified.outcome == "verified"
    assert verified.operation.proposal == new_proposal
    assert verified.operation.operation_id != failed.operation.operation_id
    assert len(c.trace.creates) == 2


def test_unexpected_failure_keeps_binding_even_if_draft_is_discarded_before_recovery(context):
    c = context
    c.trace.create_error = "unexpected"
    with pytest.raises(RuntimeError, match="after creation"):
        c.booking.execute(c.state)
    operation = c.state.booking_operation
    assert operation is not None and operation.status == "in_progress"
    _apply_state(c.state, clear_booking(c.state))
    recovered = c.booking.execute(c.state)
    assert recovered.outcome == "verified"
    assert recovered.operation.operation_id == operation.operation_id
    assert len(c.trace.creates) == 1


@pytest.mark.parametrize("status", ["in_progress", "unknown", "verified"])
@pytest.mark.parametrize("language", ["pt", "en"])
def test_abandonment_reply_does_not_claim_that_prior_calendar_attempt_was_undone(
    context, status, language
):
    c = context
    operation = BookingOperation(
        proposal=c.state.booking_proposal,
        status=status,
        event_id="known_event" if status == "verified" else None,
    )
    c.state.booking_operation = operation
    c.llm.language = language
    c.llm.confirmation_update = ConfirmationUpdate(action="abandon", proposal_id=None)
    reply = c.conversation.handle_message("one", "Discard this draft")
    assert c.state.booking_operation == operation and c.state.stage == "chatting"
    assert "nothing has been reserved or booked" not in reply.lower()
    assert "nada foi reservado ou agendado" not in reply.lower()
    if status == "verified":
        assert ("não foi cancelado" if language == "pt" else "has not been cancelled") in reply
    else:
        assert ("verificar" if language == "pt" else "needs verification") in reply


def test_conversation_operation_field_is_typed_serializable_and_not_shared(context):
    c = context
    c.booking.execute(c.state)
    assert ConversationState.model_validate_json(c.state.model_dump_json()) == c.state
    assert ConversationState().booking_operation is None
    with pytest.raises(ValidationError):
        ConversationState(booking_operation={"status": "unknown"})


def test_separate_conversation_states_receive_independent_operation_bindings(
    context, clinic_config
):
    calendar = MockCalendarService({dentist.id: [] for dentist in clinic_config.dentists})
    booking = BookingService(
        clinic_config, calendar, load_scheduling_config(), clock=lambda: context.clock[0]
    )
    first = context.state
    other_slot = first.selected_slot.model_copy(update={"dentist_id": "bruno"})
    other = first.model_copy(
        deep=True,
        update={
            "messages": [],
            "selected_slot": other_slot,
            "candidate_slots": [other_slot],
            "dentist_preference": DentistPreference(kind="specific", dentist_id="bruno"),
            "booking_proposal": BookingProposal(slot=other_slot),
        },
    )
    one = booking.execute(first)
    assert other.booking_operation is None
    two = booking.execute(other)
    assert one.outcome == two.outcome == "verified"
    assert first.booking_operation == one.operation and other.booking_operation == two.operation
    assert one.operation.operation_id != two.operation.operation_id


def test_offline_binding_demo_keeps_one_operation_across_replacement(capsys):
    from scripts.try_booking_operation_binding import main

    main()
    output = capsys.readouterr().out
    assert "Initial attempt: unknown" in output
    assert "Draft cleared; operation retained: True" in output
    assert "Replacement attempt: unknown; same operation: True" in output
    assert "Creation calls while unresolved: 1" in output
    assert "Recovered original appointment: True" in output
    assert "Total creation calls: 1" in output
