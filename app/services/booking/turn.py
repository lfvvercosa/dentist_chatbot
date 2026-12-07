"""Complete accepted chat booking actions with guarded I/O and backend-rendered results."""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from app.core.clinic_config import ClinicConfig
from app.llm.client import LLMResult, ResponseLanguage
from app.persistence.conversations import ConversationStorageError
from app.schemas.booking import BookingOperation, RescheduleProposal
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingExecutionResult, BookingService
from app.services.calendars.calendar import CalendarError
from app.services.scheduling.availability import SlotSearchError
from app.services.scheduling.booking_replies import (
    cancellation_rejected_reply,
    failed_booking_reply,
    operation_reply,
    recovered_bookings_reply,
    reschedule_summary_reply,
    reschedule_verified_reply,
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
        patient_appointments: Callable[[UUID], list[BookingOperation]] | None = None,
    ):
        self._booking = booking
        self._workflow = workflow
        self._clinic = clinic
        self._clock = clock
        self._visible_calendar_operations = visible_calendar_operations
        self._patient_appointments = patient_appointments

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
        if outcome.booking_action == "reschedule":
            return self._complete_reschedule(state, result, outcome, patient_id, save_before_write)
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
            patient_bookings = (
                {item.operation_id: item for item in self._patient_appointments(patient_id)}
                if self._patient_appointments is not None and patient_id is not None
                else None
            )
            bookings = self._booking.recover_bookings(
                state,
                use_cached_cancellations=save_before_write is None,
                visible_operations=(
                    (lambda ids: visible(patient_id, ids))
                    if visible is not None and patient_bookings is None
                    else None
                ),
                patient_bookings=patient_bookings,
            )
        except CalendarError:
            reply = (
                "Não consegui consultar os agendamentos de demonstração. Tente novamente."
                if language == "pt"
                else "I couldn’t read the demo bookings. Please try again."
            )
            return replace(outcome, reply=reply, booking_outcome="lookup_read_error")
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
                    return replace(requested, booking_outcome="lookup_completed")
        reply = recovered_bookings_reply(
            bookings, self._clinic, language, missing_reference=reference
        )
        return replace(outcome, next_state=draft, reply=reply, booking_outcome="lookup_completed")

    def _complete_reschedule(
        self,
        state: ConversationState,
        result: LLMResult,
        outcome: TurnOutcome,
        patient_id: UUID | None,
        save_before_write: Callable[[], None] | None,
    ) -> TurnOutcome:
        language = result.language

        def reply(pt: str, en: str, *, booking_outcome: str = "not_attempted") -> TurnOutcome:
            return replace(
                outcome, reply=pt if language == "pt" else en, booking_outcome=booking_outcome
            )

        if patient_id is None or save_before_write is None or self._patient_appointments is None:
            return reply(
                "Abra seu perfil de demonstração para reagendar uma consulta.",
                "Open your demo patient profile to reschedule an appointment.",
            )
        update = result.reschedule_update
        if update is None:
            raise ValueError("A reschedule action requires a structured decision")
        if update.action == "request":
            # An edited request invalidates older approval, even with missing details.
            outcome = replace(
                outcome, next_state=state.model_copy(update={"reschedule_proposal": None})
            )
        if (
            result.intent != "other"
            or result.cancellation_update is not None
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
            return reply(
                "Envie o pedido de reagendamento separadamente de outras alterações.",
                "Please send the reschedule request separately from other appointment changes.",
            )

        proposal = state.reschedule_proposal
        if update.action in ("confirm", "decline"):
            if proposal is None or proposal.proposal_id != update.proposal_id:
                return reply(
                    "Peça para reagendar e confirme o resumo que eu mostrar.",
                    "Request a reschedule and confirm the summary I show you.",
                )
            if update.action == "decline":
                return replace(
                    reply(
                        "O pedido de reagendamento foi descartado.",
                        "The reschedule request was discarded.",
                    ),
                    next_state=state.model_copy(update={"reschedule_proposal": None}),
                )
            booking = state.verified_booking(proposal.operation_id)
            if booking is None or booking.proposal.proposal_id != proposal.previous_proposal_id:
                return replace(
                    reply(
                        "A consulta mudou. Peça um novo reagendamento.",
                        "The booking changed. Request a new reschedule.",
                    ),
                    next_state=state.model_copy(update={"reschedule_proposal": None}),
                )
            pending = booking.pending_reschedule
            if pending is not None and pending.proposal_id != proposal.proposal_id:
                return replace(
                    outcome,
                    next_state=state.model_copy(update={"reschedule_proposal": None}),
                    reply=operation_reply(booking, self._clinic, language),
                )
        else:
            if update.booking_reference is None:
                return reply(
                    "Informe a referência DEMO da consulta.",
                    "Provide the booking's DEMO reference.",
                )
            matches = [
                item
                for item in self._patient_appointments(patient_id)
                if item.reference == update.booking_reference.upper()
            ]
            if len(matches) != 1:
                return reply(
                    "Não encontrei essa consulta no seu perfil.",
                    "I couldn't find that booking in your profile.",
                )
            booking = state.verified_booking(matches[0].operation_id) or matches[0]
            if booking.pending_reschedule is None:
                if update.action == "status" or booking.cancellation_status != "none":
                    return replace(outcome, reply=operation_reply(booking, self._clinic, language))
                now = self._clock()
                if booking.proposal.slot.interval.start <= now:
                    return reply(
                        "Só posso reagendar consultas futuras.",
                        "I can only move upcoming bookings.",
                    )
                if update.day is None or update.start is None:
                    return reply(
                        "Informe a nova data e o horário exato.",
                        "Provide the new date and exact start time.",
                    )
                try:
                    target = self._booking.find_reschedule_slot(
                        booking, update.day, update.start, now
                    )
                except CalendarError:
                    return reply(
                        "Não consegui consultar a agenda. Tente pedir um novo horário.",
                        "I couldn't check the calendar. Try requesting a new time.",
                        booking_outcome="reschedule_read_error",
                    )
                except SlotSearchError:
                    target = None
                if target is None:
                    return reply(
                        "Esse horário não está disponível para reagendamento.",
                        "That time is unavailable for rescheduling.",
                        booking_outcome="reschedule_unavailable",
                    )
                if state.verified_booking(booking.operation_id) is None:
                    state.completed_bookings = [*state.completed_bookings, booking]
                proposal = RescheduleProposal(
                    operation_id=booking.operation_id,
                    previous_proposal_id=booking.proposal.proposal_id,
                    target=target,
                )
                return replace(
                    outcome,
                    next_state=state.model_copy(
                        update={"reschedule_proposal": proposal, "cancellation_proposal": None}
                    ),
                    reply=reschedule_summary_reply(booking, proposal, self._clinic, language),
                    booking_outcome="reschedule_proposed",
                )
            if state.verified_booking(booking.operation_id) is None:
                state.completed_bookings = [*state.completed_bookings, booking]
                # Attach the persisted version first so reconciliation can update it conditionally.
                save_before_write()

        status = self._booking.reschedule(
            state, booking, approval=update.proposal_id, save_before_write=save_before_write
        )
        updated = state.verified_booking(booking.operation_id)
        if updated is None:
            raise ValueError("Rescheduling requires a retained verified appointment")
        if status == "moved":
            message = reschedule_verified_reply(updated, self._clinic, language)
        elif status == "pending":
            message = operation_reply(updated, self._clinic, language)
        elif status == "unavailable":
            message = reply(
                "O horário não está mais disponível. Peça um novo reagendamento.",
                "That time is no longer available. Request a new reschedule.",
            ).reply
        elif status == "read_error":
            message = reply(
                "Não consegui verificar o novo horário. Peça um novo resumo.",
                "I couldn't recheck the new time. Request a fresh summary.",
            ).reply
        else:
            message = reply(
                "Não consegui mover a consulta. Confira o agendamento e peça um novo resumo.",
                "I couldn't move the booking. Check the appointment and request a fresh summary.",
            ).reply
        return replace(
            outcome,
            next_state=state.model_copy(update={"reschedule_proposal": None}),
            reply=message,
            booking_outcome=f"reschedule_{status}",
        )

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
        if operation is None or operation.pending_reschedule is None:
            operation = next(
                (item for item in state.completed_bookings if item.pending_reschedule is not None),
                operation,
            )
        if operation is None or operation.status == "failed":
            return None
        prefix = (
            "Não consegui interpretar sua última mensagem. Este é o resultado registrado:"
            if language == "pt"
            else "I could not interpret your latest message. This is the recorded booking status:"
        )
        return f"{prefix}\n\n{operation_reply(operation, self._clinic, language)}"
