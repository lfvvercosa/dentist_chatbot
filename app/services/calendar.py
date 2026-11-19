"""Provider-neutral calendar operations and an in-memory mock for fictional data."""

from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping, Sequence
from uuid import UUID

from app.schemas.appointment import AppointmentSlot
from app.schemas.calendar import CalendarEvent, TimeInterval


class CalendarError(Exception):
    """A calendar operation failed; this never means an empty calendar or a missing event."""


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
        Reusing the operation for different details raises CalendarError without changing it.
        Unknown/unmapped dentists raise CalendarError. This method does not check availability
        or clinic rules, and its response alone does not establish verified booking success.
        """
        ...

    @abstractmethod
    def get_event(self, *, dentist_id: str, operation_id: UUID) -> CalendarEvent | None:
        """Retrieve an event by the reference known before creation, for verification/recovery.

        Return None only after a successful lookup with no event on the requested calendar.
        Unknown/unmapped dentists and failed reads raise CalendarError, never None.
        """
        ...


class MockCalendarService(CalendarService):
    """Copied busy seeds and created events for registered dentists, without network I/O.

    Use an empty sequence to register a known empty calendar. Seed values must be validated
    TimeInterval objects. unavailable_dentists simulates busy/event read failures, not write
    failures. Events and repeat protection live only for this instance's lifetime. Booking
    serialization, overlap guards, and uncertain-write simulation belong to later slices.
    """

    def __init__(
        self,
        calendars: Mapping[str, Sequence[TimeInterval]],
        *,
        unavailable_dentists: Collection[str] = (),
    ):
        self._busy = {dentist_id: tuple(intervals) for dentist_id, intervals in calendars.items()}
        self._unavailable = frozenset(unavailable_dentists)
        if not self._unavailable.issubset(self._busy):
            raise ValueError("unavailable dentists must have registered mock calendars")
        self._events: dict[UUID, CalendarEvent] = {}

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
            for event in self._events.values()
            if event.dentist_id == dentist_id and event.status == "active"
        )
        intervals = [
            TimeInterval(start=max(interval.start, window.start), end=min(interval.end, window.end))
            for interval in busy
            if interval.overlaps(window)
        ]
        return sorted(intervals, key=lambda interval: (interval.start, interval.end))

    def create_event(self, *, operation_id: UUID, slot: AppointmentSlot) -> CalendarEvent:
        self._require_registered(slot.dentist_id)
        existing = self._events.get(operation_id)
        if existing is not None:
            if (
                existing.service_id != slot.service_id
                or existing.dentist_id != slot.dentist_id
                or existing.interval != slot.interval
            ):
                raise CalendarError(
                    "Operation reference already belongs to different event details"
                )
            return existing
        event = CalendarEvent(
            event_id=f"mock_{operation_id.hex}",
            operation_id=operation_id,
            service_id=slot.service_id,
            dentist_id=slot.dentist_id,
            interval=slot.interval,
            status="active",
        )
        self._events[operation_id] = event
        return event

    def get_event(self, *, dentist_id: str, operation_id: UUID) -> CalendarEvent | None:
        self._require_readable(dentist_id)
        event = self._events.get(operation_id)
        if event is None or event.dentist_id != dentist_id:
            return None
        return event
