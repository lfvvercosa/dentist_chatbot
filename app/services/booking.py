"""Guarded single-process booking execution, deliberately outside the chat path."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import Literal
from uuid import UUID

from app.core.clinic_config import ClinicConfig
from app.core.scheduling_config import SchedulingConfig
from app.schemas.appointment import BookingProposal
from app.schemas.booking import BookingOperation
from app.schemas.conversation import ConversationState
from app.services.availability import AvailabilityService, SlotSearchError
from app.services.booking_verification import verify_booking_operation
from app.services.calendar import CalendarError, CalendarService, CalendarWriteRejected


@dataclass(frozen=True)
class BookingExecutionResult:
    """Internal outcome; only verified permits a later backend booking-success reply."""

    outcome: Literal[
        "not_approved",
        "invalid_slot",
        "slot_unavailable",
        "read_error",
        "verified",
        "failed",
        "unknown",
    ]
    operation: BookingOperation | None = None


class BookingService:
    """One shared instance owns dentist locks and operations keyed by proposal revision.

    Callers supply accepted backend state, never raw model decisions. No chat wiring exists
    yet. Conversation-wide replacement blocking/turn serialization remain later integration
    work. Locks and operation records protect only callers sharing this instance and vanish
    on restart; other calendar writers are outside this guard.
    """

    def __init__(
        self,
        clinic: ClinicConfig,
        calendar: CalendarService,
        settings: SchedulingConfig,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self._calendar = calendar
        self._availability = AvailabilityService(clinic, calendar, settings)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._dentist_locks = {dentist.id: Lock() for dentist in clinic.dentists}
        self._registry_lock = Lock()
        self._operations: dict[UUID, BookingOperation] = {}

    def execute(self, state: ConversationState) -> BookingExecutionResult:
        """Require approved exact state, recheck/create under a dentist lock, then verify.

        Repeated known operations never submit a write: verified/failed results are retained;
        unknown/in_progress records are read back using their original reference. This also
        permits reconciliation after the appointment's start has passed.
        """
        # Detach the mutable state/offers before waiting. The caller must serialize chat turns
        # before this service can safely be wired into a live conversation.
        state = state.model_copy(deep=True)
        proposal = state.booking_proposal
        if (
            state.stage != "ready_to_book"
            or proposal is None
            or proposal.slot != state.selected_slot
            or proposal.slot not in state.candidate_slots
            or state.service_id != proposal.slot.service_id
            or state.date_preference is None
            or state.time_preference is None
            or state.dentist_preference.kind == "unspecified"
        ):
            return BookingExecutionResult("not_approved")
        guard = self._dentist_locks.get(proposal.slot.dentist_id)
        if guard is None:
            return BookingExecutionResult("invalid_slot")
        with guard:
            # Register before any I/O. Rejected/stale proposals are terminal too: the caller
            # must obtain a fresh summary/approval rather than retry an old rejected slot.
            with self._registry_lock:
                existing = self._operations.get(proposal.proposal_id)
                if existing is None:
                    operation = BookingOperation(proposal=proposal)
                    self._operations[proposal.proposal_id] = operation
            if existing is not None:
                return self._resume(existing, proposal)
            try:
                # Capture a fresh clock after acquiring the guard: waiting can expire a slot.
                available = self._availability.is_slot_available(
                    proposal.slot,
                    dentist=state.dentist_preference,
                    dates=state.date_preference,
                    time_preference=state.time_preference,
                    now=self._clock(),
                )
            except SlotSearchError:
                return self._reject_before_write(operation, "invalid_slot")
            except CalendarError:
                return self._reject_before_write(operation, "read_error")
            if not available:
                return self._reject_before_write(operation, "slot_unavailable")
            # A slow calendar read can consume the remaining time before the appointment.
            write_now = self._clock()
            if write_now.utcoffset() is None or proposal.slot.interval.start <= write_now:
                return self._reject_before_write(operation, "invalid_slot")
            try:
                event = self._calendar.create_event(
                    operation_id=operation.operation_id, slot=proposal.slot
                )
            except CalendarWriteRejected:
                return self._save(operation.model_copy(update={"status": "failed"}))
            except CalendarError:
                operation = operation.model_copy(update={"status": "unknown"})
            else:
                # A creation response is not verified success. Retain its ID before read-back.
                operation = operation.model_copy(
                    update={"status": "unknown", "event_id": event.event_id}
                )
            self._save(operation)
            return self._save(verify_booking_operation(operation, self._calendar))

    def _reject_before_write(
        self,
        operation: BookingOperation,
        outcome: Literal["invalid_slot", "slot_unavailable", "read_error"],
    ) -> BookingExecutionResult:
        failed = operation.model_copy(update={"status": "failed"})
        self._save(failed)
        return BookingExecutionResult(outcome, failed)

    def _resume(
        self, operation: BookingOperation, proposal: BookingProposal
    ) -> BookingExecutionResult:
        if operation.proposal != proposal:
            return BookingExecutionResult("not_approved")
        if operation.status in ("verified", "failed"):
            return BookingExecutionResult(operation.status, operation)
        return self._save(verify_booking_operation(operation, self._calendar))

    def _save(self, operation: BookingOperation) -> BookingExecutionResult:
        with self._registry_lock:
            self._operations[operation.proposal.proposal_id] = operation
        return BookingExecutionResult(operation.status, operation)
