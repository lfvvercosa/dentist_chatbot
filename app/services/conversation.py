"""Application entry point: interpret a message, run the workflow, then save the accepted turn."""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from threading import Lock
from zoneinfo import ZoneInfo

from app.core.clinic_config import ClinicConfig
from app.llm.client import ChatMessage, LLMClient, LLMError, LLMResult, ResponseLanguage
from app.prompts.system_prompt import CalendarMode, build_turn_prompt
from app.schemas.conversation import ConversationState
from app.services.availability import AvailabilityService
from app.services.booking import BookingService
from app.services.booking_turn import BookingTurnService
from app.services.escalation import EscalationService
from app.services.scheduling import SchedulingWorkflow, TurnOutcome

logger = logging.getLogger(__name__)


class ConversationService:
    """Owns in-memory state/history and serializes complete turns per conversation.

    Locks are retained for the same lifetime as state. Different conversation IDs may run
    independently. This coordinates only callers sharing this service instance; durable
    storage and multi-process coordination remain outside V2's local runtime.
    """

    def __init__(
        self,
        llm: LLMClient,
        system_prompt: str,
        escalation: EscalationService,
        clinic: ClinicConfig,
        *,
        availability: AvailabilityService,
        clock: Callable[[], datetime] | None = None,
        booking: BookingService | None = None,
        calendar_mode: CalendarMode = "mock",
    ):
        self._llm = llm
        self._system_prompt = system_prompt
        self._calendar_mode = calendar_mode
        self._workflow = SchedulingWorkflow(
            clinic,
            escalation,
            availability,
            lookup_enabled=calendar_mode == "google_test" and booking is not None,
        )
        self._timezone = ZoneInfo(clinic.timezone)
        self._clock = clock or _utc_now
        self._states: dict[str, ConversationState] = {}
        self._turn_locks = {}
        self._lock_registry_guard = Lock()
        self._booking = booking
        self._booking_turn = (
            BookingTurnService(booking, self._workflow, clinic, self._current_time)
            if booking is not None
            else None
        )
        self._languages: dict[str, ResponseLanguage] = {}

    def handle_message(self, conversation_id: str, message: str) -> str:
        # Hold the registry guard only while obtaining a shared lock, never during a turn.
        with self._lock_registry_guard:
            guard = self._turn_locks.setdefault(conversation_id, Lock())
        with guard:
            return self._process_turn(conversation_id, message)

    def _process_turn(self, conversation_id: str, message: str) -> str:
        """Capture time/state only after acquiring this conversation's turn lock."""
        request_id = uuid.uuid4().hex
        state = self._states.setdefault(conversation_id, ConversationState())
        if self._booking is not None:
            self._booking.sync_cancellations(state)
        user_message = ChatMessage("user", message)
        start = time.perf_counter()
        try:
            now = self._current_time()
            prompt = build_turn_prompt(
                self._system_prompt,
                state,
                now=now,
                booking_enabled=self._booking_turn is not None,
                calendar_mode=self._calendar_mode,
            )
            result = self._llm.generate(prompt, [*state.messages, user_message])
            outcome = self._workflow.process(state, result, now)
        except LLMError as exc:
            logger.warning(
                "chat request_id=%s conversation_id=%s outcome=error latency_ms=%d error=%r",
                request_id,
                conversation_id,
                _elapsed_ms(start),
                str(exc),
            )
            if self._booking_turn is not None:
                fallback = self._booking_turn.interpretation_failure_reply(
                    state, self._languages.get(conversation_id, "pt")
                )
                if fallback is not None:
                    return fallback
            raise

        if outcome.start_new_booking:
            operation = state.booking_operation
            # Workflow already validated a reference to this exact verified operation.
            if operation is None or operation.status != "verified":
                raise ValueError("a new booking requires a verified prior operation")
            if all(
                item.operation_id != operation.operation_id for item in state.completed_bookings
            ):
                state.completed_bookings = [*state.completed_bookings, operation]
            state.booking_operation = None
        _apply_state(state, outcome.next_state)
        if self._booking_turn is not None:
            outcome = self._booking_turn.complete(state, result, outcome)
            _apply_state(state, outcome.next_state)
        outcome = replace(outcome, next_state=state)
        _log_success(request_id, conversation_id, result, outcome, start)
        # Save only the actual successful reply; workflows never edit message history.
        state.messages.extend([user_message, ChatMessage("assistant", outcome.reply)])
        self._languages[conversation_id] = result.language
        return outcome.reply

    def _current_time(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("the conversation clock must return a timezone-aware datetime")
        return now.astimezone(self._timezone)


def _apply_state(state: ConversationState, proposed: ConversationState) -> None:
    """Commit draft fields/history identity; calendar-operation bookkeeping is independent.

    BookingService binds operations directly to accepted state before I/O. A detached draft
    must never restore an older operation snapshot or erase a write attempt on successful apply.
    """
    if state is proposed:
        return
    state.stage = proposed.stage
    state.service_id = proposed.service_id
    state.dentist_preference = proposed.dentist_preference
    state.date_preference = proposed.date_preference
    state.time_preference = proposed.time_preference
    state.candidate_slots = proposed.candidate_slots
    state.slots_checked_at = proposed.slots_checked_at
    state.selected_slot = proposed.selected_slot
    state.booking_proposal = proposed.booking_proposal
    state.cancellation_proposal = proposed.cancellation_proposal


def _log_success(
    request_id: str, conversation_id: str, result: LLMResult, outcome: TurnOutcome, start: float
) -> None:
    # Fixed metadata only: patient text, clinic names, and provider details stay out of logs.
    status = outcome.preference_status
    logger.info(
        "chat request_id=%s conversation_id=%s outcome=ok latency_ms=%d model=%s "
        "input_tokens=%d output_tokens=%d escalation=%s intent=%s stage=%s "
        "preferences_complete=%s missing_preferences=%s preference_conflicts=%s "
        "availability=%s offered_slots=%d booking_outcome=%s",
        request_id,
        conversation_id,
        _elapsed_ms(start),
        result.model,
        result.input_tokens,
        result.output_tokens,
        result.escalation,
        result.intent,
        outcome.next_state.stage,
        status.is_complete if status is not None else None,
        (",".join(status.missing) or "none") if status is not None else None,
        (",".join(status.conflicts) or "none") if status is not None else None,
        outcome.availability_outcome,
        outcome.offered_slots,
        outcome.booking_outcome,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _elapsed_ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)
