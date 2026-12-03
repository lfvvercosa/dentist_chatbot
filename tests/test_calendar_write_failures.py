"""Definite versus uncertain mock creation outcomes, with stable-operation recovery."""

from uuid import uuid4

import pytest

from app.schemas.appointment import AppointmentSlot
from app.schemas.calendar import TimeInterval
from app.services.calendars.calendar import (
    CalendarError,
    CalendarWriteRejected,
    CalendarWriteUnknown,
    MockCalendarService,
)


@pytest.fixture
def slot():
    return AppointmentSlot(
        service_id="cleaning",
        dentist_id="ana",
        interval=TimeInterval(start="2026-11-19T12:00:00Z", end="2026-11-19T12:45:00Z"),
    )


def test_definite_failure_leaves_no_event_and_allows_same_operation_after_reconciliation(slot):
    operation_id = uuid4()
    seed = TimeInterval(start="2026-11-19T13:00:00Z", end="2026-11-19T14:00:00Z")
    calendar = MockCalendarService({"ana": [seed]}, create_failures={operation_id: "reject"})
    with pytest.raises(CalendarWriteRejected, match="before writing") as error:
        calendar.create_event(operation_id=operation_id, slot=slot)
    assert isinstance(error.value, CalendarError)
    assert not isinstance(error.value, CalendarWriteUnknown)
    assert str(operation_id) not in str(error.value)
    assert calendar.get_event(dentist_id="ana", operation_id=operation_id) is None
    assert calendar.get_busy_intervals("ana", slot.interval) == []
    assert calendar.get_busy_intervals("ana", seed) == [seed]

    created = calendar.create_event(operation_id=operation_id, slot=slot)
    assert created.operation_id == operation_id
    assert calendar.get_event(dentist_id="ana", operation_id=operation_id) == created
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]


def test_lost_response_is_unknown_but_read_back_recovers_event_without_another_write(slot):
    operation_id = uuid4()
    calendar = MockCalendarService({"ana": []}, create_failures={operation_id: "response_lost"})
    with pytest.raises(CalendarWriteUnknown, match="outcome is unknown") as error:
        calendar.create_event(operation_id=operation_id, slot=slot)
    assert isinstance(error.value, CalendarError)
    assert not isinstance(error.value, CalendarWriteRejected)
    assert str(operation_id) not in str(error.value)

    recovered = calendar.get_event(dentist_id="ana", operation_id=operation_id)
    assert recovered is not None
    assert recovered.operation_id == operation_id
    assert recovered.service_id == slot.service_id
    assert recovered.dentist_id == slot.dentist_id
    assert recovered.interval == slot.interval
    assert recovered.status == "active"
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]
    # Exercise adapter repeat protection only after looking up the uncertain operation.
    assert calendar.create_event(operation_id=operation_id, slot=slot) == recovered
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]


def test_rejected_conflicting_retry_does_not_prove_the_operation_has_no_event(slot):
    operation_id = uuid4()
    calendar = MockCalendarService({"ana": []}, create_failures={operation_id: "response_lost"})
    with pytest.raises(CalendarWriteUnknown):
        calendar.create_event(operation_id=operation_id, slot=slot)
    original = calendar.get_event(dentist_id="ana", operation_id=operation_id)
    changed = AppointmentSlot.model_validate(slot.model_dump() | {"service_id": "consultation"})
    with pytest.raises(CalendarWriteRejected, match="different event details"):
        calendar.create_event(operation_id=operation_id, slot=changed)
    assert calendar.get_event(dentist_id="ana", operation_id=operation_id) == original
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]


def test_read_failure_after_lost_response_stays_an_error_and_does_not_erase_creation(slot):
    operation_id = uuid4()
    calendar = MockCalendarService(
        {"ana": []},
        unavailable_dentists=["ana"],
        create_failures={operation_id: "response_lost"},
    )
    with pytest.raises(CalendarWriteUnknown):
        calendar.create_event(operation_id=operation_id, slot=slot)
    with pytest.raises(CalendarError, match="read is unavailable"):
        calendar.get_event(dentist_id="ana", operation_id=operation_id)
    # Low-level repeat protection still retains the event; this is not verified success.
    existing = calendar.create_event(operation_id=operation_id, slot=slot)
    assert existing.operation_id == operation_id
    assert existing.interval == slot.interval
    with pytest.raises(CalendarError, match="read is unavailable"):
        calendar.get_event(dentist_id="ana", operation_id=operation_id)


def test_unknown_dentist_rejects_without_consuming_the_injected_failure(slot):
    operation_id = uuid4()
    calendar = MockCalendarService({"ana": []}, create_failures={operation_id: "reject"})
    unknown = AppointmentSlot.model_validate(slot.model_dump() | {"dentist_id": "unknown"})
    with pytest.raises(CalendarWriteRejected, match="No calendar is registered"):
        calendar.create_event(operation_id=operation_id, slot=unknown)
    with pytest.raises(CalendarWriteRejected, match="before writing"):
        calendar.create_event(operation_id=operation_id, slot=slot)
    assert calendar.get_event(dentist_id="ana", operation_id=operation_id) is None
    assert calendar.create_event(operation_id=operation_id, slot=slot).operation_id == operation_id


def test_failure_configuration_is_copied_and_operations_are_independent(slot):
    rejected_id, unknown_id, normal_id = uuid4(), uuid4(), uuid4()
    failures = {rejected_id: "reject", unknown_id: "response_lost"}
    calendar = MockCalendarService({"ana": [], "bruno": []}, create_failures=failures)
    failures.clear()
    other_slot = AppointmentSlot.model_validate(slot.model_dump() | {"dentist_id": "bruno"})

    normal = calendar.create_event(operation_id=normal_id, slot=other_slot)
    with pytest.raises(CalendarWriteRejected):
        calendar.create_event(operation_id=rejected_id, slot=slot)
    with pytest.raises(CalendarWriteUnknown):
        calendar.create_event(operation_id=unknown_id, slot=slot)
    assert calendar.get_event(dentist_id="ana", operation_id=rejected_id) is None
    assert calendar.get_event(dentist_id="ana", operation_id=unknown_id) is not None
    assert calendar.get_event(dentist_id="bruno", operation_id=normal_id) == normal
    assert calendar.get_busy_intervals("ana", slot.interval) == [slot.interval]
    assert calendar.get_busy_intervals("bruno", slot.interval) == [slot.interval]


@pytest.mark.parametrize(
    "failures",
    [
        {"not-a-uuid": "reject"},
        {str(uuid4()): "response_lost"},
        {uuid4(): "unsupported"},
        {uuid4(): None},
        {uuid4(): True},
    ],
)
def test_invalid_failure_configuration_is_rejected(failures):
    with pytest.raises(ValueError, match="UUID keys and reject/response_lost values"):
        MockCalendarService({"ana": []}, create_failures=failures)


def test_failure_demo_shows_missing_after_rejection_and_recovery_after_lost_response(capsys):
    from scripts.try_mock_calendar_failures import main

    main()
    output = capsys.readouterr().out
    assert "Definite failure: CalendarWriteRejected" in output
    assert "Read-back after rejection: None" in output
    assert "Busy intervals after rejection: 0" in output
    assert "Uncertain outcome: CalendarWriteUnknown" in output
    assert "Recovered matching active event: True" in output
    assert "Same-operation repeat returns recovered event: True" in output
    assert "Busy intervals after recovery and repeat: 1" in output
