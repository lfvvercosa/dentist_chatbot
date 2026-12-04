"""Complete accepted chat booking actions with guarded I/O and backend-rendered results."""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from app.core.clinic_config import ClinicConfig
from app.llm.client import LLMResult, ResponseLanguage
from app.persistence.conversations import ConversationStorageError
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingExecutionResult, BookingService
from app.services.calendars.calendar import CalendarError
from app.services.scheduling.booking_replies import (
    cancellation_rejected_reply,
    failed_booking_reply,
    operation_reply,
    recovered_bookings_reply,
    stale_slot_reply,
)
from app.services.scheduling.confirmation import clear_booking
from app.services.scheduling.workflow import SchedulingWorkflow, TurnOutcome

logger = logging.getLogger(__name__)


class BookingTurnService:
    def __init__(
        self,
        booking: BookingService,
        workflow: SchedulingWorkflow,
        clinic: ClinicConfig,
        clock: Callable[[], datetime],
        *,
        visible_calendar_operations: Callable[[UUID | None, list[UUID]], set[UUID]] | None = None,
    ):
        self._booking = booking
        self._workflow = workflow
        self._clinic = clinic
        self._clock = clock
        self._visible_calendar_operations = visible_calendar_operations

    def complete(
        self,
        state: ConversationState,
        result: LLMResult,
        outcome: TurnOutcome,
        *,
        save_before_write: Callable[[], None] | None = None,
        patient_id: UUID | None = None,
    ) -> TurnOutcome:
        if outcome.booking_action == "none":
            return outcome
        if outcome.booking_action in ("cancel", "reconcile_cancellation"):
            return self._complete_cancellation(
                state, result.language, outcome, save_before_write=save_before_write
            )
        if outcome.booking_action == "lookup":
            return self._recover_bookings(
                state,
                result.language,
                outcome,
                save_before_write=save_before_write,
                patient_id=patient_id,
            )
        try:
            execution = self._booking.execute(state, save_before_write=save_before_write)
        except ConversationStorageError:
            raise
        except Exception:
            # Preserve side effects even when an adapter violates its error contract. Never
            # log raw exceptions: provider payloads may contain sensitive appointment data.
            operation = state.booking_operation
            if operation is None:
                raise
            logger.warning("booking outcome=unknown reason=unexpected_calendar_error")
            if operation.status != "verified":
                operation = operation.model_copy(update={"status": "unknown"})
                state.booking_operation = operation
            execution = BookingExecutionResult(operation.status, operation)

        if execution.outcome in ("verified", "unknown"):
            draft = clear_booking(state).model_copy(
                update={"stage": "booked" if execution.outcome == "verified" else "booking_unknown"}
            )
            reply = operation_reply(execution.operation, self._clinic, result.language)
            if result.booking_answer:
                reply = f"{result.booking_answer}\n\n{reply}"
            return replace(
                outcome,
                next_state=draft,
                reply=reply,
                booking_outcome=execution.outcome,
            )
        if execution.outcome in ("slot_unavailable", "invalid_slot"):
            refreshed = self._workflow.refresh_offers(state, result, self._clock())
            return replace(
                refreshed,
                reply=f"{stale_slot_reply(result.language)}\n\n{refreshed.reply}",
                booking_outcome=execution.outcome,
            )
        draft = state.model_copy(
            update={
                "stage": "collecting_preferences",
                "candidate_slots": [],
                "slots_checked_at": None,
                "selected_slot": None,
                "booking_proposal": None,
            }
        )
        reply = failed_booking_reply(self._clinic, result.language)
        if result.booking_answer:
            reply = f"{result.booking_answer}\n\n{reply}"
        return replace(
            outcome,
            next_state=draft,
            reply=reply,
            booking_outcome=execution.outcome,
        )

    def _recover_bookings(
        self,
        state: ConversationState,
        language: ResponseLanguage,
        outcome: TurnOutcome,
        *,
        save_before_write: Callable[[], None] | None = None,
        patient_id: UUID | None = None,
    ) -> TurnOutcome:
        try:
            visible = self._visible_calendar_operations
            bookings = self._booking.recover_bookings(
                state,
                use_cached_cancellations=save_before_write is None,
                visible_operations=(lambda ids: visible(patient_id, ids)) if visible else None,
            )
        except CalendarError:
            reply = (
                "Não consegui consultar os agendamentos de demonstração. Tente novamente."
                if language == "pt"
                else "I couldn’t read the demo bookings. Please try again."
            )
            return replace(outcome, reply=reply)
        draft = state.model_copy(update={"cancellation_proposal": None})
        reference = outcome.lookup_reference
        if reference is not None:
            matches = [item for item in bookings if item.reference == reference.upper()]
            if len(matches) == 1:
                booking = state.verified_booking(matches[0].operation_id)
                if booking is not None:
                    requested = self._workflow.cancellation_request(draft, booking, language)
                    if requested.booking_action == "reconcile_cancellation":
                        return self._complete_cancellation(
                            state, language, requested, save_before_write=save_before_write
                        )
                    return requested
        reply = recovered_bookings_reply(
            bookings, self._clinic, language, missing_reference=reference
        )
        return replace(outcome, next_state=draft, reply=reply)

    def _complete_cancellation(
        self,
        state: ConversationState,
        language: ResponseLanguage,
        outcome: TurnOutcome,
        *,
        save_before_write: Callable[[], None] | None = None,
    ) -> TurnOutcome:
        operation_id = outcome.cancellation_operation_id
        if operation_id is None:
            raise ValueError("Cancellation requires a saved booking operation ID.")
        status = self._booking.cancel(
            state,
            operation_id=operation_id,
            approval_id=outcome.cancellation_approval,
            save_before_write=save_before_write,
        )
        draft = state.model_copy(update={"cancellation_proposal": None})
        booking = state.verified_booking(operation_id)
        if status == "rejected" or booking is None:
            reply = cancellation_rejected_reply(language)
        else:
            if (
                state.booking_operation is not None
                and state.booking_operation.operation_id == operation_id
            ):
                draft.stage = "cancelled" if status == "cancelled" else "cancellation_unknown"
            reply = operation_reply(booking, self._clinic, language)
        return replace(
            outcome, next_state=draft, reply=reply, booking_outcome=f"cancellation_{status}"
        )

    def interpretation_failure_reply(
        self, state: ConversationState, language: ResponseLanguage
    ) -> str | None:
        """A failed later model call cannot hide a recorded write; no new turn is accepted."""
        operation = state.booking_operation
        if operation is None or operation.status == "failed":
            return None
        prefix = (
            "Não consegui interpretar sua última mensagem. Este é o resultado registrado:"
            if language == "pt"
            else "I could not interpret your latest message. This is the recorded booking status:"
        )
        return f"{prefix}\n\n{operation_reply(operation, self._clinic, language)}"
