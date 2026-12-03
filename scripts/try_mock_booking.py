"""Offline mock creation/read-back demo; no chat, model, or network.

Run from the repo root: uv run python -m scripts.try_mock_booking
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.core.clinic_config import load_clinic_config
from app.schemas.appointment import AppointmentSlot
from app.schemas.calendar import TimeInterval
from app.services.calendars.calendar import CalendarService, MockCalendarService


def main() -> None:
    clinic = load_clinic_config()
    timezone = ZoneInfo(clinic.timezone)
    service = clinic.services[0]
    dentist = next(item for item in clinic.dentists if item.id == service.dentist_ids[0])
    start = datetime(2026, 11, 19, 9, tzinfo=timezone)
    # Measure elapsed service duration in UTC, as the availability calculator does.
    interval = TimeInterval(
        start=start, end=start.astimezone(UTC) + timedelta(minutes=service.duration_minutes)
    )
    slot = AppointmentSlot(service_id=service.id, dentist_id=dentist.id, interval=interval)
    calendar: CalendarService = MockCalendarService({item.id: [] for item in clinic.dentists})
    operation_id = uuid4()

    print(f"In-memory mock creation; fictional date 2026-11-19; timezone {clinic.timezone}")
    print(f"Service: {service.name}; dentist: {dentist.name}")
    print(f"Exact interval: {interval.start.isoformat()} to {interval.end.isoformat()}")
    print(f"Operation reference: {operation_id}")
    print(
        f"Busy intervals before creation: {len(calendar.get_busy_intervals(dentist.id, interval))}"
    )

    created = calendar.create_event(operation_id=operation_id, slot=slot)
    print(f"Created event: {created.event_id}; status: {created.status}")
    retrieved = calendar.get_event(dentist_id=dentist.id, operation_id=operation_id)
    matches = (
        retrieved is not None
        and retrieved.operation_id == operation_id
        and retrieved.event_id == created.event_id
        and retrieved.service_id == slot.service_id
        and retrieved.dentist_id == slot.dentist_id
        and retrieved.interval == slot.interval
        and retrieved.status == "active"
    )
    print(f"Read-back matches requested details: {matches}")

    repeated = calendar.create_event(operation_id=operation_id, slot=slot)
    print(f"Repeated creation returns the same event: {repeated == created}")
    print(f"Busy intervals after repeat: {len(calendar.get_busy_intervals(dentist.id, interval))}")
    print("This isolated demo uses mocks; active API chat also supports guarded mock booking.")


if __name__ == "__main__":
    main()
