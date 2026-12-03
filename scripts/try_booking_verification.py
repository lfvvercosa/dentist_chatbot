"""Offline operation tracking and read-back verification; no chat, model, or network.

Run from the repo root: uv run python -m scripts.try_booking_verification
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.clinic_config import load_clinic_config
from app.schemas.appointment import AppointmentSlot, BookingProposal
from app.schemas.booking import BookingOperation
from app.schemas.calendar import TimeInterval
from app.services.booking.verification import verify_booking_operation
from app.services.calendars.calendar import (
    CalendarWriteRejected,
    CalendarWriteUnknown,
    MockCalendarService,
)


def main() -> None:
    clinic = load_clinic_config()
    service = clinic.services[0]
    start = datetime(2026, 11, 19, 9, tzinfo=ZoneInfo(clinic.timezone))
    slot = AppointmentSlot(
        service_id=service.id,
        dentist_id=service.dentist_ids[0],
        interval=TimeInterval(
            start=start, end=start.astimezone(UTC) + timedelta(minutes=service.duration_minutes)
        ),
    )
    proposal = BookingProposal(slot=slot)
    print("Fictional operations in separate mock instances; no chat booking authorization")
    for label, failure in (
        ("Normal creation", None),
        ("Rejected creation", "reject"),
        ("Lost response", "response_lost"),
    ):
        operation = BookingOperation(proposal=proposal)
        calendar = MockCalendarService(
            {dentist.id: [] for dentist in clinic.dentists},
            create_failures={operation.operation_id: failure} if failure else None,
        )
        stages = [operation.status]
        # Only the standalone demo submits writes. Save the operation before the first call.
        try:
            created = calendar.create_event(operation_id=operation.operation_id, slot=slot)
        except CalendarWriteRejected:
            # This is the first submission of a fresh operation, with no earlier unknown result.
            operation = operation.model_copy(update={"status": "failed"})
        except CalendarWriteUnknown:
            operation = operation.model_copy(update={"status": "unknown"})
        else:
            operation = operation.model_copy(update={"event_id": created.event_id})
        stages.append(operation.status)
        if operation.status != "failed":
            operation = verify_booking_operation(operation, calendar)
            stages.append(operation.status)
        print(f"{label}: {' -> '.join(stages)}")
        print(
            f"  Busy intervals: {len(calendar.get_busy_intervals(slot.dentist_id, slot.interval))}"
        )
    print("This isolated demo uses mocks; active API chat also supports guarded mock booking.")


if __name__ == "__main__":
    main()
