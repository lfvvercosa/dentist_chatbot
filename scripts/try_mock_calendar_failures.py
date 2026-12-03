"""Offline definite/uncertain creation failures; no chat, model, or network.

Run from the repo root: uv run python -m scripts.try_mock_calendar_failures
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.core.clinic_config import load_clinic_config
from app.schemas.appointment import AppointmentSlot
from app.schemas.calendar import TimeInterval
from app.services.calendars.calendar import (
    CalendarWriteRejected,
    CalendarWriteUnknown,
    MockCalendarService,
)


def main() -> None:
    clinic = load_clinic_config()
    service = clinic.services[0]
    dentist_id = service.dentist_ids[0]
    start = datetime(2026, 11, 19, 9, tzinfo=ZoneInfo(clinic.timezone))
    slot = AppointmentSlot(
        service_id=service.id,
        dentist_id=dentist_id,
        interval=TimeInterval(
            start=start, end=start.astimezone(UTC) + timedelta(minutes=service.duration_minutes)
        ),
    )
    rejected_id, uncertain_id = uuid4(), uuid4()
    calendar = MockCalendarService(
        {dentist.id: [] for dentist in clinic.dentists},
        create_failures={rejected_id: "reject", uncertain_id: "response_lost"},
    )
    print("In-memory mock; fictional exact slot; two independent creation operations")
    try:
        calendar.create_event(operation_id=rejected_id, slot=slot)
    except CalendarWriteRejected as exc:
        print(f"Definite failure: {type(exc).__name__}")
    missing = calendar.get_event(dentist_id=dentist_id, operation_id=rejected_id)
    print(f"Read-back after rejection: {missing}")
    print(
        "Busy intervals after rejection: "
        f"{len(calendar.get_busy_intervals(dentist_id, slot.interval))}"
    )

    try:
        calendar.create_event(operation_id=uncertain_id, slot=slot)
    except CalendarWriteUnknown as exc:
        print(f"Uncertain outcome: {type(exc).__name__}")
    recovered = calendar.get_event(dentist_id=dentist_id, operation_id=uncertain_id)
    matches = (
        recovered is not None
        and recovered.operation_id == uncertain_id
        and recovered.service_id == slot.service_id
        and recovered.dentist_id == slot.dentist_id
        and recovered.interval == slot.interval
        and recovered.status == "active"
    )
    print(f"Recovered matching active event: {matches}")
    repeated = calendar.create_event(operation_id=uncertain_id, slot=slot)
    print(f"Same-operation repeat returns recovered event: {repeated == recovered}")
    print(
        "Busy intervals after recovery and repeat: "
        f"{len(calendar.get_busy_intervals(dentist_id, slot.interval))}"
    )
    print("This isolated demo uses mocks; active API chat also supports guarded mock booking.")


if __name__ == "__main__":
    main()
