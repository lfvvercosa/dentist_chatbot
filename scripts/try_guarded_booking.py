"""Offline guarded booking from fictional approved backend state; no chat/model/network.

Run from the repo root: uv run python -m scripts.try_guarded_booking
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
from app.services.calendars.calendar import MockCalendarService
from app.services.scheduling.availability import AvailabilityService


def main() -> None:
    clinic = load_clinic_config()
    settings = load_scheduling_config()
    now = datetime(2026, 11, 19, 9, tzinfo=ZoneInfo(clinic.timezone))
    service = clinic.services[0]
    dentist = DentistPreference(kind="specific", dentist_id=service.dentist_ids[0])
    dates = DatePreference(start_date="2026-11-20", end_date="2026-11-20")
    preference = TimePreference(kind="window", start_time="09:00", end_time="09:00")
    calendar = MockCalendarService({dentist.id: [] for dentist in clinic.dentists})
    availability = AvailabilityService(clinic, calendar, settings)
    slots = availability.find_slots(
        service_id=service.id,
        dentist=dentist,
        dates=dates,
        time_preference=preference,
        now=now,
    )
    slot = slots[0]
    pending = ConversationState(
        stage="awaiting_confirmation",
        service_id=service.id,
        dentist_preference=dentist,
        date_preference=dates,
        time_preference=preference,
        candidate_slots=slots,
        slots_checked_at=now,
        selected_slot=slot,
        booking_proposal=BookingProposal(slot=slot),
    )
    booking = BookingService(clinic, calendar, settings, clock=lambda: now)
    print("Fictional date 2026-11-20; fixed clock 2026-11-19; standalone mock only")
    print(f"Pending summary: {booking.execute(pending).outcome}")
    # Synthetic approval fixture; live consent is enforced by the existing chat workflow.
    approved = pending.model_copy(update={"stage": "ready_to_book"})
    first = booking.execute(approved)
    repeated = booking.execute(approved)
    print(f"Approved summary: {first.outcome}")
    print(
        f"Repeated execution: {repeated.outcome}; "
        f"same operation: {first.operation == repeated.operation}"
    )
    # A different conversation starts without the first conversation's operation binding.
    competing = pending.model_copy(
        update={"stage": "ready_to_book", "booking_proposal": BookingProposal(slot=slot)}
    )
    print(f"Competing summary for the occupied slot: {booking.execute(competing).outcome}")
    print(
        "Busy intervals in selected slot: "
        f"{len(calendar.get_busy_intervals(slot.dentist_id, slot.interval))}"
    )
    print("This isolated demo uses mocks; active API chat also supports guarded mock booking.")


if __name__ == "__main__":
    main()
