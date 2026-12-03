"""Offline operation retention across draft withdrawal/replacement; no chat writes.

Run from the repo root: uv run python -m scripts.try_booking_operation_binding
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from app.core.clinic_config import load_clinic_config
from app.core.scheduling_config import load_scheduling_config
from app.schemas.appointment import (
    BookingProposal,
    DatePreference,
    DentistPreference,
    TimePreference,
)
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingService
from app.services.calendars.calendar import CalendarError, MockCalendarService
from app.services.scheduling.availability import AvailabilityService
from app.services.scheduling.confirmation import clear_booking


class ReadFailureCalendar(MockCalendarService):
    """Force failed read-back after creation, then allow same-reference recovery."""

    def __init__(self, calendars):
        super().__init__(calendars)
        self.fail_verification = True
        self.creation_calls = 0

    def create_event(self, *, operation_id, slot):
        self.creation_calls += 1
        return super().create_event(operation_id=operation_id, slot=slot)

    def get_event(self, *, dentist_id, operation_id):
        if self.fail_verification:
            raise CalendarError("simulated verification read failure")
        return super().get_event(dentist_id=dentist_id, operation_id=operation_id)


def main() -> None:
    clinic = load_clinic_config()
    settings = load_scheduling_config()
    now = datetime(2026, 11, 19, 9, tzinfo=ZoneInfo(clinic.timezone))
    calendar = ReadFailureCalendar({dentist.id: [] for dentist in clinic.dentists})
    availability = AvailabilityService(clinic, calendar, settings)
    booking = BookingService(clinic, calendar, settings, clock=lambda: now)
    service = clinic.services[0]
    dentist = DentistPreference(kind="specific", dentist_id=service.dentist_ids[0])
    dates = DatePreference(start_date="2026-11-20", end_date="2026-11-20")

    def approved_state(hour, operation=None):
        preference = TimePreference(
            kind="window", start_time=f"{hour:02d}:00", end_time=f"{hour:02d}:00"
        )
        slots = availability.find_slots(
            service_id=service.id,
            dentist=dentist,
            dates=dates,
            time_preference=preference,
            now=now,
        )
        # Fictional approval fixture; live chat still does not invoke BookingService.
        return ConversationState(
            stage="ready_to_book",
            service_id=service.id,
            dentist_preference=dentist,
            date_preference=dates,
            time_preference=preference,
            candidate_slots=slots,
            slots_checked_at=now,
            selected_slot=slots[0],
            booking_proposal=BookingProposal(slot=slots[0]),
            booking_operation=operation,
        )

    state = approved_state(9)
    first = booking.execute(state)
    original = state.booking_operation
    print(f"Initial attempt: {first.outcome}")
    state = clear_booking(state)
    print(f"Draft cleared; operation retained: {state.booking_operation == original}")
    state = approved_state(10, operation=state.booking_operation)
    blocked = booking.execute(state)
    print(
        f"Replacement attempt: {blocked.outcome}; same operation: {blocked.operation == original}"
    )
    print(f"Creation calls while unresolved: {calendar.creation_calls}")
    calendar.fail_verification = False
    recovered = booking.execute(state)
    print(
        "Recovered original appointment: "
        f"{recovered.outcome == 'verified' and recovered.operation.proposal == original.proposal}"
    )
    print(f"Total creation calls: {calendar.creation_calls}")
    print("Fictional mock only; no chat writes, real calendars, or network calls.")


if __name__ == "__main__":
    main()
