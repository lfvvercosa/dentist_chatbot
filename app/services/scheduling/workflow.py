"""Route one interpreted turn through the ordinary Python scheduling workflow."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from app.core.clinic_config import ClinicConfig
from app.llm.client import LLMResult, ResponseLanguage
from app.schemas.booking import BookingOperation, CancellationProposal, CancellationUpdate
from app.schemas.conversation import ConversationState
from app.services.calendars.calendar import CalendarError
from app.services.scheduling.availability import AvailabilityService, SlotSearchError
from app.services.scheduling.booking_replies import cancellation_summary_reply, operation_reply
from app.services.scheduling.confirmation import (
    clear_booking,
    resolve_confirmation,
    withdraw_booking,
)
from app.services.scheduling.preference_updates import PreferenceResolver
from app.services.scheduling.preferences import PreferenceStatus, missing_preference_reply
from app.services.scheduling.slot_offers import (
    calendar_read_error_reply,
    no_slot_reply,
    slot_offer_reply,
    slot_search_error_reply,
)
from app.services.scheduling.slot_selection import resolve_slot_selection

AvailabilityOutcome = Literal["not_searched", "found", "none_found", "invalid_search", "read_error"]


@dataclass(frozen=True)
class TurnOutcome:
    """Proposed state/reply and diagnostic metadata; ConversationService owns the commit."""

    next_state: ConversationState
    reply: str
    preference_status: PreferenceStatus | None = None
    availability_outcome: AvailabilityOutcome = "not_searched"
    booking_action: Literal[
        "none",
        "execute",
        "reconcile",
        "status",
        "cancel",
        "reconcile_cancellation",
        "lookup",
        "reschedule",
    ] = "none"
    cancellation_operation_id: UUID | None = None
    cancellation_approval: UUID | None = None
    lookup_reference: str | None = None
    start_new_booking: bool = False
    booking_outcome: str = "not_attempted"

    @property
    def offered_slots(self) -> int:
        return len(self.next_state.candidate_slots) if self.availability_outcome == "found" else 0


class SchedulingWorkflow:
    def __init__(
        self,
        clinic: ClinicConfig,
        availability: AvailabilityService,
        *,
        lookup_enabled: bool = False,
    ):
        self._clinic = clinic
        self._availability = availability
        self._preferences = PreferenceResolver(clinic)
        self._lookup_enabled = lookup_enabled

    def process(self, state: ConversationState, result: LLMResult, now: datetime) -> TurnOutcome:
        """Return a proposed turn; now is the caller's captured clinic-local clock."""
        if result.reschedule_update is not None:
            return TurnOutcome(next_state=state, reply=result.text, booking_action="reschedule")
        if result.cancellation_update is not None:
            return self._cancellation_turn(state, result, result.cancellation_update)
        if self._lookup_enabled and result.booking_lookup and result.intent == "other":
            return TurnOutcome(next_state=state, reply=result.text, booking_action="lookup")
        withdrawal = withdraw_booking(state, result)
        if withdrawal is not None:
            draft, reply = withdrawal
            return TurnOutcome(next_state=draft, reply=reply)
        operation = state.booking_operation
        if operation is not None and operation.status != "failed" and result.intent == "booking":
            if operation.pending_reschedule is not None:
                return TurnOutcome(
                    next_state=state,
                    reply=operation_reply(operation, self._clinic, result.language),
                )
            if state.cancellation_proposal is not None:
                state = state.model_copy(update={"cancellation_proposal": None})
            if operation.cancellation_status == "unknown":
                return TurnOutcome(
                    next_state=state,
                    reply=operation_reply(operation, self._clinic, result.language),
                    booking_action="reconcile_cancellation",
                    cancellation_operation_id=operation.operation_id,
                )
            update = result.booking_request_update
            can_start_new = (
                operation.status == "verified"
                and update is not None
                and update.action == "new"
                and update.operation_id == operation.operation_id
                and (
                    result.confirmation_update is None
                    or result.confirmation_update.action == "keep"
                )
                and (result.slot_update is None or result.slot_update.action == "keep")
            )
            if can_start_new:
                # Validate new preferences before archiving/resetting the previous result.
                draft = clear_booking(state).model_copy(update={"booking_operation": None})
                new_turn = self._booking_turn(draft, result, now)
                prefix = (
                    "Vamos iniciar um pedido separado. Seu agendamento de demonstração anterior "
                    "permanece inalterado."
                    if result.language == "pt"
                    else "Let's start a separate appointment request. Your previous demo booking "
                    "remains unchanged."
                )
                return replace(
                    new_turn, reply=f"{prefix}\n\n{new_turn.reply}", start_new_booking=True
                )
            reply = operation_reply(operation, self._clinic, result.language)
            if operation.cancellation_status == "cancelled":
                return TurnOutcome(next_state=state, reply=reply)
            return TurnOutcome(
                next_state=state,
                reply=reply,
                booking_action="status" if operation.status == "verified" else "reconcile",
            )
        if result.intent != "booking":
            return TurnOutcome(next_state=state, reply=result.text)
        return self._booking_turn(state, result, now)

    def _cancellation_turn(
        self, state: ConversationState, result: LLMResult, update: CancellationUpdate
    ) -> TurnOutcome:
        language = result.language
        if (
            result.intent != "other"
            or result.booking_lookup
            or any(
                change is not None and change.action != "keep"
                for change in (
                    result.service_update,
                    result.dentist_update,
                    result.date_update,
                    result.time_update,
                    result.slot_update,
                    result.confirmation_update,
                    result.booking_request_update,
                )
            )
        ):
            reply = (
                "Envie o pedido de cancelamento separadamente de outras alterações."
                if language == "pt"
                else "Please send the cancellation separately from any other appointment changes."
            )
            return TurnOutcome(next_state=state, reply=reply)
        if update.action == "request":
            operation = self._cancellable_booking(state, update.reference_id)
            if self._lookup_enabled and update.booking_reference is not None:
                known = [state.booking_operation, *state.completed_bookings]
                matches = {
                    booking.operation_id: booking
                    for booking in known
                    if booking is not None
                    and booking.status == "verified"
                    and booking.reference == update.booking_reference.upper()
                }
                if len(matches) == 1:
                    operation = next(iter(matches.values()))
            if operation is not None:
                return self.cancellation_request(state, operation, language)
            if self._lookup_enabled:
                return TurnOutcome(
                    next_state=state,
                    reply=result.text,
                    booking_action="lookup",
                    lookup_reference=update.booking_reference,
                )
            reply = (
                "Posso cancelar apenas o agendamento de demonstração atual "
                "verificado nesta conversa."
                if language == "pt"
                else "I can only cancel the current verified demo booking from this chat."
            )
            return TurnOutcome(next_state=state, reply=reply)
        proposal = state.cancellation_proposal
        operation = (
            self._cancellable_booking(state, proposal.operation_id)
            if proposal is not None and proposal.proposal_id == update.reference_id
            else None
        )
        if operation is None or operation.proposal.proposal_id != proposal.booking_proposal_id:
            reply = (
                "Peça para cancelar o agendamento e confirme o resumo que eu mostrar."
                if language == "pt"
                else "Please request cancellation and confirm the summary I show you."
            )
            return TurnOutcome(next_state=state, reply=reply)
        if update.action == "decline":
            reply = (
                "O agendamento de demonstração foi mantido."
                if language == "pt"
                else "I’ve kept the demo booking."
            )
            return TurnOutcome(
                next_state=state.model_copy(update={"cancellation_proposal": None}), reply=reply
            )
        return TurnOutcome(
            next_state=state,
            reply=cancellation_summary_reply(operation, self._clinic, language),
            booking_action="cancel",
            cancellation_operation_id=operation.operation_id,
            cancellation_approval=update.reference_id,
        )

    def _cancellable_booking(
        self, state: ConversationState, operation_id: UUID | None
    ) -> BookingOperation | None:
        if operation_id is None:
            return None
        current = state.booking_operation
        if self._lookup_enabled or (current is not None and current.operation_id == operation_id):
            return state.verified_booking(operation_id)
        return None

    def cancellation_request(
        self, state: ConversationState, operation: BookingOperation, language: ResponseLanguage
    ) -> TurnOutcome:
        if operation.pending_reschedule is not None:
            return TurnOutcome(
                next_state=state, reply=operation_reply(operation, self._clinic, language)
            )
        if operation.cancellation_status != "none":
            return TurnOutcome(
                next_state=state,
                reply=operation_reply(operation, self._clinic, language),
                booking_action=(
                    "reconcile_cancellation"
                    if operation.cancellation_status == "unknown"
                    else "none"
                ),
                cancellation_operation_id=operation.operation_id,
            )
        proposal = CancellationProposal(
            operation_id=operation.operation_id, booking_proposal_id=operation.proposal.proposal_id
        )
        return TurnOutcome(
            next_state=state.model_copy(
                update={"cancellation_proposal": proposal, "reschedule_proposal": None}
            ),
            reply=cancellation_summary_reply(operation, self._clinic, language),
        )

    def _booking_turn(
        self, state: ConversationState, result: LLMResult, now: datetime
    ) -> TurnOutcome:
        resolved = self._preferences.resolve(state, result, now)
        draft = resolved.next_state
        reply = resolved.clarification
        availability_outcome: AvailabilityOutcome = "not_searched"
        booking_action = "none"
        if reply is None and not resolved.has_clear_update:
            if resolved.status.is_complete:
                selection = (
                    resolve_slot_selection(state, result, self._clinic, now)
                    if not resolved.preferences_changed
                    else None
                )
                if selection is not None:
                    draft, reply = selection
                    confirmation = resolve_confirmation(state, result, self._clinic, now)
                    if confirmation is not None:
                        draft, reply = confirmation
                        update = result.confirmation_update
                        if (
                            draft.stage == "ready_to_book"
                            and update is not None
                            and update.action == "confirm"
                            and draft.booking_proposal is not None
                            and update.proposal_id == draft.booking_proposal.proposal_id
                        ):
                            booking_action = "execute"
                else:
                    reply, availability_outcome = self._search_slots(draft, result, now)
            else:
                reply = missing_preference_reply(
                    resolved.status, result.language, eligible_dentists=resolved.eligible_dentists
                )
            if reply is not None and result.booking_answer:
                reply = f"{result.booking_answer}\n\n{reply}"
        return TurnOutcome(
            next_state=draft,
            reply=reply or result.text,
            preference_status=resolved.status,
            availability_outcome=availability_outcome,
            booking_action=booking_action,
        )

    def refresh_offers(
        self, state: ConversationState, result: LLMResult, now: datetime
    ) -> TurnOutcome:
        """A stale approved slot must get new offers/selection/confirmation, never substitution."""
        draft = state.model_copy(
            update={
                "stage": "collecting_preferences",
                "candidate_slots": [],
                "slots_checked_at": None,
                "selected_slot": None,
                "booking_proposal": None,
            }
        )
        return self._booking_turn(draft, result, now)

    def _search_slots(
        self, draft: ConversationState, result: LLMResult, now: datetime
    ) -> tuple[str, AvailabilityOutcome]:
        try:
            draft.candidate_slots = self._availability.find_slots(
                service_id=draft.service_id,
                dentist=draft.dentist_preference,
                dates=draft.date_preference,
                time_preference=draft.time_preference,
                now=now,
            )
        except SlotSearchError as exc:
            return slot_search_error_reply(exc, result.language), "invalid_search"
        except CalendarError:
            return calendar_read_error_reply(result.language), "read_error"
        if not draft.candidate_slots:
            return no_slot_reply(draft, self._clinic, result.language), "none_found"
        draft.stage = "offering_slots"
        draft.slots_checked_at = now.astimezone(UTC)
        return slot_offer_reply(draft.candidate_slots, self._clinic, result.language), "found"
