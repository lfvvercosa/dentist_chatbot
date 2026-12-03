"""Read back an exact operation and verify it without creating or retrying an event."""

from app.schemas.booking import BookingOperation
from app.schemas.calendar import CalendarEvent
from app.services.calendars.calendar import CalendarError, CalendarService


def verify_booking_operation(
    operation: BookingOperation, calendar: CalendarService
) -> BookingOperation:
    """Return a detached record containing the latest verification result.

    Missing, mismatched, cancelled, or unreadable events leave the result unknown, never
    definitely failed. Even a missing lookup after an uncertain write is insufficient to
    authorize a new reference or another write. Preserve the exact proposal, operation ID,
    and any known event ID in all outcomes. This performs a fresh read on every call; it
    does not implement workflow retries, authorization, or durable operation tracking.
    """
    try:
        event = calendar.get_event(
            dentist_id=operation.proposal.slot.dentist_id,
            operation_id=operation.operation_id,
        )
    except CalendarError:
        event = None
    if event is None or not _matches_operation(operation, event):
        return operation.model_copy(update={"status": "unknown"})
    return operation.model_copy(update={"status": "verified", "event_id": event.event_id})


def _matches_operation(operation: BookingOperation, event: CalendarEvent) -> bool:
    """Pure comparison of provider data with the backend's saved exact request."""
    slot = operation.proposal.slot
    return (
        event.operation_id == operation.operation_id
        and event.dentist_id == slot.dentist_id
        and event.service_id == slot.service_id
        and event.interval == slot.interval
        and event.status == "active"
        and (operation.event_id is None or event.event_id == operation.event_id)
    )
