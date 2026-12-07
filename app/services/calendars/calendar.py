"""Provider-neutral calendar operations and an in-memory mock for fictional data."""

from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping, Sequence
from typing import Literal
from uuid import UUID

from app.schemas.appointment import AppointmentSlot
from app.schemas.calendar import CalendarEvent, TimeInterval


class CalendarError(Exception):
    """A calendar operation failed; this never means an empty calendar or a missing event."""


class CalendarWriteRejected(CalendarError):
    """This call definitely made no new write; an event from an earlier call may still exist."""


class CalendarWriteUnknown(CalendarError):
    """A write may have happened; reconcile the same operation before considering any retry."""


class CalendarService(ABC):
    """Provider-independent I/O; callers enforce approval, clinic rules, and booking guards."""

    @abstractmethod
    def get_busy_intervals(self, dentist_id: str, window: TimeInterval) -> list[TimeInterval]:
        """Return busy intervals clipped to window, sorted by (start, end), without merging.

        Both the window and results use [start, end) semantics and UTC timestamps.
        Return [] only after a successful read with no overlapping busy intervals.
        Raise CalendarError for an unknown/unmapped dentist or a failed read.
        This read neither checks clinic rules nor reserves or creates an appointment.
        """
        ...

    @abstractmethod
    def create_event(self, *, operation_id: UUID, slot: AppointmentSlot) -> CalendarEvent:
        """Create an active event from a validated slot using a caller-owned stable UUID.

        The same operation and exact details return the existing event without another write.
        Reusing the operation for different details or an unknown/unmapped dentist raises
        CalendarWriteRejected without changing any event. A definite write failure raises
        CalendarWriteRejected; an uncertain outcome raises CalendarWriteUnknown. Neither a
        generic CalendarError nor a read failure proves that no event exists. This method
        does not check availability or clinic rules, and its response alone does not establish
        verified booking success.
        """
        ...

    @abstractmethod
    def get_event(self, *, dentist_id: str, operation_id: UUID) -> CalendarEvent | None:
        """Retrieve an event by the reference known before creation, for verification/recovery.

        Return None only after a successful lookup with no event on the requested calendar.
        Unknown/unmapped dentists and failed reads raise CalendarError, never None.
        """
        ...

    @abstractmethod
    def cancel_event(self, expected: CalendarEvent) -> None:
        """Cancel the exact event or leave an already missing/cancelled event unchanged.

        Reject mismatched details and definite write failures. Ambiguous writes require
        read-back. The caller supplies an approved, previously verified event.
        """
        ...

    def is_event_cancelled(self, expected: CalendarEvent) -> bool:
        """Check whether the verified event is missing or has been marked cancelled."""
        current = self.get_event(dentist_id=expected.dentist_id, operation_id=expected.operation_id)
        return current is None or current == expected.model_copy(update={"status": "cancelled"})

    def reschedule_event(self, expected: CalendarEvent, target: TimeInterval) -> None:
        """Move an exact active event within its calendar, keeping its identity."""
        raise CalendarWriteRejected("This calendar does not support moving demo bookings.")

    def list_demo_events(self) -> list[CalendarEvent]:
        """Read active, app-created bookings from the configured test calendars."""
        raise CalendarError("This calendar does not support recovering demo bookings.")


class MockCalendarService(CalendarService):
    """Copied busy seeds and created events for registered dentists, without network I/O.

    Use an empty sequence to register a known empty calendar. Seed values must be validated
    TimeInterval objects. unavailable_dentists simulates busy/event read failures, not write
    failures. create_failures configures one-use failures by operation UUID: reject before
    writing or response_lost after storing the event. Existing events are resolved before
    injecting failures. Events and repeat protection live only for this instance's lifetime.
    Booking serialization, overlap guards, and workflow recovery belong to later slices.
    """

    def __init__(
        self,
        calendars: Mapping[str, Sequence[TimeInterval]],
        *,
        unavailable_dentists: Collection[str] = (),
        create_failures: Mapping[UUID, Literal["reject", "response_lost"]] | None = None,
    ):
        self._busy = {dentist_id: tuple(intervals) for dentist_id, intervals in calendars.items()}
        self._unavailable = frozenset(unavailable_dentists)
        if not self._unavailable.issubset(self._busy):
            raise ValueError("unavailable dentists must have registered mock calendars")
        self._events: dict[UUID, CalendarEvent] = {}
        self._create_failures = dict(create_failures or {})
        if any(
            not isinstance(operation_id, UUID) or failure not in ("reject", "response_lost")
            for operation_id, failure in self._create_failures.items()
        ):
            raise ValueError("create failures require UUID keys and reject/response_lost values")

    def _require_registered(self, dentist_id: str) -> None:
        if dentist_id not in self._busy:
            raise CalendarError("No calendar is registered for the requested dentist")

    def _require_readable(self, dentist_id: str) -> None:
        self._require_registered(dentist_id)
        if dentist_id in self._unavailable:
            raise CalendarError("Calendar read is unavailable")

    def get_busy_intervals(self, dentist_id: str, window: TimeInterval) -> list[TimeInterval]:
        self._require_readable(dentist_id)
        busy = [*self._busy[dentist_id]]
        busy.extend(
            event.interval
            for event in tuple(self._events.values())
            if event.dentist_id == dentist_id and event.status == "active"
        )
        intervals = [
            TimeInterval(start=max(interval.start, window.start), end=min(interval.end, window.end))
            for interval in busy
            if interval.overlaps(window)
        ]
        return sorted(intervals, key=lambda interval: (interval.start, interval.end))

    def create_event(self, *, operation_id: UUID, slot: AppointmentSlot) -> CalendarEvent:
        try:
            self._require_registered(slot.dentist_id)
        except CalendarError as exc:
            raise CalendarWriteRejected(str(exc)) from exc
        existing = self._events.get(operation_id)
        if existing is not None:
            if (
                existing.service_id != slot.service_id
                or existing.dentist_id != slot.dentist_id
                or existing.interval != slot.interval
            ):
                raise CalendarWriteRejected(
                    "Operation reference already belongs to different event details"
                )
            return existing
        failure = self._create_failures.pop(operation_id, None)
        if failure == "reject":
            raise CalendarWriteRejected("Calendar creation was rejected before writing")
        event = CalendarEvent(
            event_id=f"mock_{operation_id.hex}",
            operation_id=operation_id,
            service_id=slot.service_id,
            dentist_id=slot.dentist_id,
            interval=slot.interval,
            status="active",
        )
        self._events[operation_id] = event
        if failure == "response_lost":
            raise CalendarWriteUnknown("Calendar creation outcome is unknown")
        return event

    def get_event(self, *, dentist_id: str, operation_id: UUID) -> CalendarEvent | None:
        self._require_readable(dentist_id)
        event = self._events.get(operation_id)
        if event is None or event.dentist_id != dentist_id:
            return None
        return event

    def cancel_event(self, expected: CalendarEvent) -> None:
        try:
            self._require_readable(expected.dentist_id)
        except CalendarError as exc:
            raise CalendarWriteRejected(str(exc)) from exc
        current = self._events.get(expected.operation_id)
        cancelled = expected.model_copy(update={"status": "cancelled"})
        if current is None or current == cancelled:
            return
        if current != expected or current.status != "active":
            raise CalendarWriteRejected(
                "Calendar event no longer matches the approved cancellation."
            )
        self._events[expected.operation_id] = cancelled

    def reschedule_event(self, expected: CalendarEvent, target: TimeInterval) -> None:
        try:
            current = self.get_event(
                dentist_id=expected.dentist_id, operation_id=expected.operation_id
            )
        except CalendarError as exc:
            raise CalendarWriteRejected(
                "Calendar event could not be checked before moving"
            ) from exc
        if current != expected or expected.status != "active":
            raise CalendarWriteRejected("Calendar event no longer matches the approved move")
        self._events[expected.operation_id] = expected.model_copy(update={"interval": target})
