"""Mock event creation, operation reuse, and read-back; no credentials or network."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.core.scheduling_config import load_scheduling_config
from app.schemas.appointment import (
    AppointmentSlot,
    DatePreference,
    DentistPreference,
    TimePreference,
)
from app.schemas.calendar import CalendarEvent, TimeInterval
from app.services.calendars.calendar import (
    CalendarError,
    CalendarService,
    CalendarWriteRejected,
    MockCalendarService,
)
from app.services.scheduling.availability import AvailabilityService

OPERATION_ID = UUID("00000000-0000-4000-8000-000000000001")


@pytest.fixture
def slot():
    return AppointmentSlot(
        service_id="cleaning",
        dentist_id="ana",
        interval=TimeInterval(start="2026-11-19T12:00:00Z", end="2026-11-19T12:45:00Z"),
    )


@pytest.fixture
def calendar():
    return MockCalendarService({"ana": [], "bruno": []})


def test_create_and_read_back_exact_immutable_event(calendar: CalendarService, slot):
    assert calendar.get_event(dentist_id="ana", operation_id=OPERATION_ID) is None
    created = calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    assert created.event_id
    assert created.operation_id == OPERATION_ID
    assert created.service_id == slot.service_id
    assert created.dentist_id == slot.dentist_id
    assert created.interval == slot.interval
    assert created.status == "active"
    assert calendar.get_event(dentist_id="ana", operation_id=OPERATION_ID) == created
    assert CalendarEvent.model_validate_json(created.model_dump_json()) == created
    with pytest.raises(ValidationError):
        created.status = "cancelled"
    with pytest.raises(ValidationError):
        created.interval.start = slot.interval.end


def test_cancel_requires_exact_details_and_releases_mock_availability(calendar, slot):
    event = calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    with pytest.raises(CalendarWriteRejected):
        calendar.cancel_event(event.model_copy(update={"event_id": "other"}))
    assert calendar.get_busy_intervals(slot.dentist_id, slot.interval) == [slot.interval]

    calendar.cancel_event(event)
    calendar.cancel_event(event)
    assert calendar.is_event_cancelled(event)
    assert calendar.get_busy_intervals(slot.dentist_id, slot.interval) == []


@pytest.mark.parametrize(
    "change",
    [
        {"event_id": ""},
        {"event_id": 123},
        {"operation_id": "invalid"},
        {"service_id": "Invalid service"},
        {"dentist_id": "Invalid dentist"},
        {"status": "unknown"},
        {"interval": {"start": "2026-11-19T12:00:00", "end": "2026-11-19T12:45:00Z"}},
        {"unexpected": True},
    ],
)
def test_event_record_rejects_invalid_provider_data(calendar, slot, change):
    values = calendar.create_event(operation_id=OPERATION_ID, slot=slot).model_dump()
    with pytest.raises(ValidationError):
        CalendarEvent.model_validate(values | change)


def test_event_record_requires_explicit_status(calendar, slot):
    values = calendar.create_event(operation_id=OPERATION_ID, slot=slot).model_dump()
    del values["status"]
    with pytest.raises(ValidationError):
        CalendarEvent.model_validate(values)


def test_repeat_creation_and_equivalent_offsets_leave_one_busy_event(calendar, slot):
    created = calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    equivalent = AppointmentSlot(
        service_id=slot.service_id,
        dentist_id=slot.dentist_id,
        interval=TimeInterval(start="2026-11-19T09:00:00-03:00", end="2026-11-19T09:45:00-03:00"),
    )
    for candidate in (slot, equivalent, slot):
        assert calendar.create_event(operation_id=OPERATION_ID, slot=candidate) == created
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]


@pytest.mark.parametrize(
    "change",
    [
        {"service_id": "consultation"},
        {"dentist_id": "bruno"},
        {"interval": TimeInterval(start="2026-11-19T12:15:00Z", end="2026-11-19T12:45:00Z")},
        {"interval": TimeInterval(start="2026-11-19T12:00:00Z", end="2026-11-19T13:00:00Z")},
    ],
)
def test_conflicting_operation_reuse_preserves_original_and_other_calendar(calendar, slot, change):
    original = calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    changed = AppointmentSlot.model_validate(slot.model_dump() | change)
    with pytest.raises(CalendarError, match="different event details") as error:
        calendar.create_event(operation_id=OPERATION_ID, slot=changed)
    assert str(OPERATION_ID) not in str(error.value)
    assert calendar.get_event(dentist_id="ana", operation_id=OPERATION_ID) == original
    assert calendar.get_event(dentist_id="bruno", operation_id=OPERATION_ID) is None
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]
    assert calendar.get_busy_intervals("bruno", slot.interval) == []


def test_distinct_operations_have_distinct_events_and_preserve_dentist_isolation(calendar, slot):
    first = calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    other_slot = AppointmentSlot.model_validate(slot.model_dump() | {"dentist_id": "bruno"})
    second = calendar.create_event(operation_id=uuid4(), slot=other_slot)
    assert second.event_id != first.event_id
    assert calendar.get_event(dentist_id="ana", operation_id=second.operation_id) is None
    assert calendar.get_event(dentist_id="bruno", operation_id=OPERATION_ID) is None
    assert calendar.get_event(dentist_id="bruno", operation_id=second.operation_id) == second
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]
    assert calendar.get_busy_intervals("bruno", slot.interval) == [other_slot.interval]


def test_created_events_and_seeds_are_sorted_clipped_and_keep_half_open_edges(slot):
    seed = TimeInterval(start="2026-11-19T13:00:00Z", end="2026-11-19T14:00:00Z")
    calendar = MockCalendarService({"ana": [seed]})
    calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    window = TimeInterval(start="2026-11-19T12:15:00Z", end="2026-11-19T13:30:00Z")
    expected = [
        TimeInterval(start=window.start, end=slot.interval.end),
        TimeInterval(start=seed.start, end=window.end),
    ]
    result = calendar.get_busy_intervals("ana", window)
    assert result == expected
    result.clear()
    assert calendar.get_busy_intervals("ana", window) == expected
    gap = TimeInterval(start=slot.interval.end, end=seed.start)
    assert calendar.get_busy_intervals("ana", gap) == []


def test_unknown_dentist_cannot_create_or_hide_read_failure(calendar, slot):
    unknown_slot = AppointmentSlot.model_validate(slot.model_dump() | {"dentist_id": "unknown"})
    with pytest.raises(CalendarError, match="No calendar is registered"):
        calendar.create_event(operation_id=OPERATION_ID, slot=unknown_slot)
    with pytest.raises(CalendarError, match="No calendar is registered"):
        calendar.get_event(dentist_id="unknown", operation_id=OPERATION_ID)
    assert calendar.get_event(dentist_id="ana", operation_id=OPERATION_ID) is None
    assert calendar.get_busy_intervals("ana", slot.interval) == []


def test_event_read_failure_is_never_missing_even_when_creation_succeeded(slot):
    calendar = MockCalendarService({"ana": [], "bruno": []}, unavailable_dentists=["ana"])
    with pytest.raises(CalendarError, match="read is unavailable"):
        calendar.get_event(dentist_id="ana", operation_id=OPERATION_ID)
    # The existing failure switch is read-only; successful creation cannot establish read-back.
    created = calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    assert created.status == "active"
    with pytest.raises(CalendarError, match="read is unavailable"):
        calendar.get_event(dentist_id="ana", operation_id=OPERATION_ID)
    with pytest.raises(CalendarError, match="read is unavailable"):
        calendar.get_busy_intervals("ana", slot.interval)
    assert calendar.get_event(dentist_id="bruno", operation_id=OPERATION_ID) is None


def test_mock_events_do_not_survive_a_new_instance(calendar, slot):
    calendar.create_event(operation_id=OPERATION_ID, slot=slot)
    restarted = MockCalendarService({"ana": []})
    assert restarted.get_event(dentist_id="ana", operation_id=OPERATION_ID) is None
    assert restarted.get_busy_intervals("ana", slot.interval) == []


def test_availability_excludes_a_slot_created_in_the_shared_mock(clinic_config):
    calendar = MockCalendarService({dentist.id: [] for dentist in clinic_config.dentists})
    availability = AvailabilityService(clinic_config, calendar, load_scheduling_config())
    search = {
        "service_id": "cleaning",
        "dentist": DentistPreference(kind="specific", dentist_id="ana"),
        "dates": DatePreference(start_date="2026-11-19", end_date="2026-11-19"),
        "time_preference": TimePreference(kind="any", start_time=None, end_time=None),
        "now": datetime(2026, 11, 18, 12, tzinfo=UTC),
    }
    offered = availability.find_slots(**search)
    selected = offered[0]
    calendar.create_event(operation_id=OPERATION_ID, slot=selected)
    remaining = availability.find_slots(**search)
    assert remaining
    assert all(not candidate.interval.overlaps(selected.interval) for candidate in remaining)


def test_creation_demo_shows_read_back_and_one_event_after_repeat(capsys):
    from scripts.try_mock_booking import main

    main()
    output = capsys.readouterr().out
    assert "Busy intervals before creation: 0" in output
    assert "Read-back matches requested details: True" in output
    assert "Repeated creation returns the same event: True" in output
    assert "Busy intervals after repeat: 1" in output
