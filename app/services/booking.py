"""Guarded single-process booking execution shared by chat and standalone demos."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import Literal
from uuid import UUID

from app.core.clinic_config import ClinicConfig
from app.core.scheduling_config import SchedulingConfig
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

    Callers supply accepted backend state, never raw model decisions. Chat passes canonical
    conversation state under its turn lock. Operations are
    attached to that state before calendar I/O and survive draft changes. Locks/records protect
    only callers sharing this instance and vanish on restart; other calendar writers are
    outside this guard.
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

        An attached in_progress/unknown operation is reconciled before inspecting any new
        draft. Verified results are retained, even after draft withdrawal. Failed operations
        allow a fresh approved proposal, but the same rejected revision stays terminal.
        Draft/history fields are never edited here; operation bookkeeping is bound immediately
        and deliberately survives a later exception or failed conversation turn.
        """
        operation = state.booking_operation
        if operation is not None and operation.status != "failed":
            guard = self._dentist_locks.get(operation.proposal.slot.dentist_id)
            if guard is None:
                # A removed/unmapped dentist must not enable a replacement write.
                return self._resume(state, operation)
            with guard:
                return self._resume(state, state.booking_operation or operation)
        # Detach draft/offers before waiting; ConversationService holds the turn lock.
        draft = state.model_copy(deep=True)
        proposal = draft.booking_proposal
        if (
            draft.stage != "ready_to_book"
            or proposal is None
            or proposal.slot != draft.selected_slot
            or proposal.slot not in draft.candidate_slots
            or draft.service_id != proposal.slot.service_id
            or draft.date_preference is None
            or draft.time_preference is None
            or draft.dentist_preference.kind == "unspecified"
        ):
            return BookingExecutionResult("not_approved")
        guard = self._dentist_locks.get(proposal.slot.dentist_id)
        if guard is None:
            return BookingExecutionResult("invalid_slot")
        with guard:
            # A simultaneous execution may have bound this same conversation while waiting.
            if state.booking_operation is not None and state.booking_operation.status != "failed":
                return self._resume(state, state.booking_operation)
            # Register before any I/O. Rejected/stale proposals are terminal too: the caller
            # must obtain a fresh summary/approval rather than retry an old rejected slot.
            with self._registry_lock:
                existing = self._operations.get(proposal.proposal_id)
                if existing is None:
                    operation = BookingOperation(proposal=proposal)
                    self._operations[proposal.proposal_id] = operation
                    state.booking_operation = operation
            if existing is not None:
                if existing.proposal != proposal:
                    return BookingExecutionResult("not_approved")
                return self._resume(state, existing)
            try:
                # Capture a fresh clock after acquiring the guard: waiting can expire a slot.
                available = self._availability.is_slot_available(
                    proposal.slot,
                    dentist=draft.dentist_preference,
                    dates=draft.date_preference,
                    time_preference=draft.time_preference,
                    now=self._clock(),
                )
            except SlotSearchError:
                return self._reject_before_write(state, operation, "invalid_slot")
            except CalendarError:
                return self._reject_before_write(state, operation, "read_error")
            if not available:
                return self._reject_before_write(state, operation, "slot_unavailable")
            # A slow calendar read can consume the remaining time before the appointment.
            write_now = self._clock()
            if write_now.utcoffset() is None or proposal.slot.interval.start <= write_now:
                return self._reject_before_write(state, operation, "invalid_slot")
            try:
                event = self._calendar.create_event(
                    operation_id=operation.operation_id, slot=proposal.slot
                )
            except CalendarWriteRejected:
                return self._save(state, operation.model_copy(update={"status": "failed"}))
            except CalendarError:
                operation = operation.model_copy(update={"status": "unknown"})
            else:
                # A creation response is not verified success. Retain its ID before read-back.
                operation = operation.model_copy(
                    update={"status": "unknown", "event_id": event.event_id}
                )
            self._save(state, operation)
            return self._save(state, verify_booking_operation(operation, self._calendar))

    def _reject_before_write(
        self,
        state: ConversationState,
        operation: BookingOperation,
        outcome: Literal["invalid_slot", "slot_unavailable", "read_error"],
    ) -> BookingExecutionResult:
        failed = operation.model_copy(update={"status": "failed"})
        self._save(state, failed)
        return BookingExecutionResult(outcome, failed)

    def _resume(
        self, state: ConversationState, operation: BookingOperation
    ) -> BookingExecutionResult:
        if operation.status in ("verified", "failed"):
            return self._save(state, operation)
        return self._save(state, verify_booking_operation(operation, self._calendar))

    def _save(
        self, state: ConversationState, operation: BookingOperation
    ) -> BookingExecutionResult:
        with self._registry_lock:
            self._operations[operation.proposal.proposal_id] = operation
            state.booking_operation = operation
        return BookingExecutionResult(operation.status, operation)
