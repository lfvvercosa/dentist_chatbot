"""Guarded single-process booking execution shared by chat and standalone demos."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import Literal
from uuid import UUID

from app.core.clinic_config import ClinicConfig
from app.core.scheduling_config import SchedulingConfig
from app.schemas.appointment import AppointmentSlot, BookingProposal
from app.schemas.booking import BookingOperation
from app.schemas.calendar import CalendarEvent
from app.schemas.conversation import ConversationState
from app.services.booking.verification import verify_booking_operation
from app.services.calendars.calendar import CalendarError, CalendarService, CalendarWriteRejected
from app.services.scheduling.availability import AvailabilityService, SlotSearchError

logger = logging.getLogger(__name__)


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
        self._cancellations: dict[UUID, Literal["none", "unknown", "cancelled"]] = {}
        self._service_dentists = {
            service.id: set(service.dentist_ids) for service in clinic.services
        }

    def recover_bookings(
        self,
        state: ConversationState,
        *,
        use_cached_cancellations: bool = True,
        visible_operations: Callable[[list[UUID]], set[UUID]] | None = None,
    ) -> list[BookingOperation]:
        """Read live demo events into history without replacing the current chat operation."""
        events = self._calendar.list_demo_events()
        if visible_operations is not None:
            visible = visible_operations([event.operation_id for event in events])
            events = [event for event in events if event.operation_id in visible]
        archived = {booking.operation_id: booking for booking in state.completed_bookings}
        current = state.booking_operation
        current_id = current.operation_id if current is not None else None
        with self._registry_lock:
            cancellations = dict(self._cancellations) if use_cached_cancellations else {}
        recovered = []
        for event in events:
            if event.dentist_id not in self._service_dentists.get(event.service_id, ()):
                continue
            known = (
                current if event.operation_id == current_id else archived.get(event.operation_id)
            )
            cancellation_status = cancellations.get(
                event.operation_id, known.cancellation_status if known is not None else "none"
            )
            if cancellation_status == "cancelled":
                continue
            slot = AppointmentSlot(
                service_id=event.service_id, dentist_id=event.dentist_id, interval=event.interval
            )
            proposal = (
                known.proposal
                if known is not None and known.proposal.slot == slot
                else BookingProposal(slot=slot)
            )
            booking = BookingOperation(
                operation_id=event.operation_id,
                event_id=event.event_id,
                proposal=proposal,
                status="verified",
                cancellation_status=cancellation_status,
            )
            recovered.append(booking)
            if booking.operation_id != current_id:
                archived[booking.operation_id] = booking
        state.completed_bookings = list(archived.values())
        return recovered

    def sync_cancellations(self, state: ConversationState) -> None:
        """Reflect cancellations from another local chat before interpreting this turn."""
        with self._registry_lock:
            if not self._cancellations:
                return
            statuses = dict(self._cancellations)
        current = state.booking_operation
        if current is not None and current.status == "verified":
            status = statuses.get(current.operation_id)
            if status is not None and status != current.cancellation_status:
                state.booking_operation = current.model_copy(update={"cancellation_status": status})
                if state.stage in ("booked", "cancellation_unknown", "cancelled"):
                    state.stage = {
                        "none": "booked",
                        "unknown": "cancellation_unknown",
                        "cancelled": "cancelled",
                    }[status]
        state.completed_bookings = [
            item.model_copy(update={"cancellation_status": status})
            if (status := statuses.get(item.operation_id)) is not None
            and status != item.cancellation_status
            else item
            for item in state.completed_bookings
        ]

    def execute(
        self, state: ConversationState, *, save_before_write: Callable[[], None] | None = None
    ) -> BookingExecutionResult:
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
            previous_operation = state.booking_operation
            if previous_operation is not None and previous_operation.status != "failed":
                return self._resume(state, previous_operation)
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
            if save_before_write is not None:
                try:
                    save_before_write()
                except Exception:
                    # Release the in-memory registration so a retry can reload the database state.
                    with self._registry_lock:
                        del self._operations[proposal.proposal_id]
                        state.booking_operation = previous_operation
                    raise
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

    def cancel(
        self,
        state: ConversationState,
        *,
        operation_id: UUID,
        approval_id: UUID | None,
        save_before_write: Callable[[], None] | None = None,
    ) -> Literal["cancelled", "unknown", "rejected"]:
        operation = state.verified_booking(operation_id)
        if operation is None:
            return "rejected"
        guard = self._dentist_locks.get(operation.proposal.slot.dentist_id)
        if guard is None:
            return "rejected"

        with guard:
            current = state.verified_booking(operation_id)
            if current is None or current.event_id is None:
                return "rejected"
            saved_status = current.cancellation_status
            if save_before_write is None:
                with self._registry_lock:
                    saved_status = self._cancellations.get(operation_id, saved_status)
            if saved_status == "cancelled":
                self._save_cancellation(state, current, "cancelled")
                return "cancelled"
            slot = current.proposal.slot
            expected = CalendarEvent(
                event_id=current.event_id,
                operation_id=current.operation_id,
                dentist_id=slot.dentist_id,
                service_id=slot.service_id,
                interval=slot.interval,
                status="active",
            )
            if saved_status == "none":
                proposal = state.cancellation_proposal
                if (
                    proposal is None
                    or proposal.operation_id != current.operation_id
                    or proposal.proposal_id != approval_id
                ):
                    return "rejected"
                self._save_cancellation(state, current, "unknown")
                if save_before_write is not None:
                    try:
                        save_before_write()
                    except Exception:
                        self._save_cancellation(state, current, "none")
                        raise
                try:
                    self._calendar.cancel_event(expected)
                except CalendarWriteRejected:
                    self._save_cancellation(state, current, "none")
                    return "rejected"
                except CalendarError:
                    pass  # A lost reply still permits read-back of the exact event.
                except Exception:
                    logger.warning("cancellation outcome=unknown reason=unexpected_calendar_error")
            try:
                if self._calendar.is_event_cancelled(expected):
                    self._save_cancellation(state, current, "cancelled")
                    return "cancelled"
            except CalendarError:
                pass
            except Exception:
                logger.warning("cancellation outcome=unknown reason=unexpected_calendar_read_error")
            self._save_cancellation(state, current, "unknown")
            return "unknown"

    def _save_cancellation(
        self,
        state: ConversationState,
        booking: BookingOperation,
        status: Literal["none", "unknown", "cancelled"],
    ) -> None:
        updated = booking.model_copy(update={"cancellation_status": status})
        with self._registry_lock:
            self._cancellations[booking.operation_id] = status
        if (
            state.booking_operation is not None
            and state.booking_operation.operation_id == booking.operation_id
        ):
            self._save(state, updated)
        else:
            state.completed_bookings = [
                updated if item.operation_id == booking.operation_id else item
                for item in state.completed_bookings
            ]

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
