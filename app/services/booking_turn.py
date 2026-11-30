"""Complete accepted chat booking actions with guarded I/O and backend-rendered results."""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from app.core.clinic_config import ClinicConfig
from app.llm.client import LLMResult, ResponseLanguage
from app.schemas.conversation import ConversationState
from app.services.booking import BookingExecutionResult, BookingService
from app.services.booking_replies import failed_booking_reply, operation_reply, stale_slot_reply
from app.services.confirmation import clear_booking
from app.services.scheduling import SchedulingWorkflow, TurnOutcome

logger = logging.getLogger(__name__)


class BookingTurnService:
    def __init__(
        self,
        booking: BookingService,
        workflow: SchedulingWorkflow,
        clinic: ClinicConfig,
        clock: Callable[[], datetime],
    ):
        self._booking = booking
        self._workflow = workflow
        self._clinic = clinic
        self._clock = clock

    def complete(
        self, state: ConversationState, result: LLMResult, outcome: TurnOutcome
    ) -> TurnOutcome:
        if outcome.booking_action == "none":
            return outcome
        try:
            execution = self._booking.execute(state)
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
