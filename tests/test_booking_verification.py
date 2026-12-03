"""Exact read-back comparison and immutable operation tracking, with no network or chat writes."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.appointment import AppointmentSlot, BookingProposal
from app.schemas.booking import BookingOperation
from app.schemas.calendar import CalendarEvent, TimeInterval
from app.services.booking.verification import verify_booking_operation
from app.services.calendars.calendar import CalendarError, CalendarWriteUnknown, MockCalendarService


@pytest.fixture
def operation():
    return BookingOperation(
        proposal=BookingProposal(
            slot=AppointmentSlot(
                service_id="cleaning",
                dentist_id="ana",
                interval=TimeInterval(start="2026-11-19T12:00:00Z", end="2026-11-19T12:45:00Z"),
            )
        )
    )


@pytest.fixture
def event(operation):
    slot = operation.proposal.slot
    return CalendarEvent(
        event_id="provider_event_one",
        operation_id=operation.operation_id,
        service_id=slot.service_id,
        dentist_id=slot.dentist_id,
        interval=slot.interval,
        status="active",
    )


class ReadBackCalendar(MockCalendarService):
    """Return controlled provider records/errors, and fail if verification attempts a write."""

    def __init__(self, event=None, *, read_error=False):
        super().__init__({"ana": []})
        self.event = event
        self.read_error = read_error
        self.reads = []

    def get_event(self, *, dentist_id, operation_id):
        self.reads.append((dentist_id, operation_id))
        if self.read_error:
            raise CalendarError("simulated read failure")
        return self.event

    def create_event(self, *, operation_id, slot):
        raise AssertionError("verification must never create an event")


def test_operation_starts_with_backend_uuid_and_exact_immutable_proposal(operation):
    assert operation.status == "in_progress"
    assert operation.event_id is None
    assert operation.operation_id != operation.proposal.proposal_id
    assert BookingOperation(proposal=operation.proposal).operation_id != operation.operation_id
    with pytest.raises(ValidationError):
        operation.status = "verified"
    with pytest.raises(ValidationError):
        operation.proposal.slot.service_id = "consultation"


@pytest.mark.parametrize(
    "change",
    [
        {"operation_id": "invalid"},
        {"status": "booked"},
        {"event_id": ""},
        {"event_id": 123},
        {"unexpected": True},
        {"status": "verified", "event_id": None},
    ],
)
def test_operation_rejects_invalid_records(operation, change):
    with pytest.raises(ValidationError):
        BookingOperation.model_validate(operation.model_dump() | change)


@pytest.mark.parametrize("status", ["in_progress", "verified", "failed", "unknown"])
def test_operation_states_round_trip_as_json(operation, status):
    values = operation.model_dump() | {"status": status}
    if status == "verified":
        values["event_id"] = "provider_event_one"
    record = BookingOperation.model_validate(values)
    assert BookingOperation.model_validate_json(record.model_dump_json()) == record


def test_matching_read_back_marks_detached_operation_verified(operation, event):
    calendar = ReadBackCalendar(event)
    verified = verify_booking_operation(operation, calendar)
    assert verified.status == "verified"
    assert verified.event_id == event.event_id
    assert verified.operation_id == operation.operation_id
    assert verified.proposal == operation.proposal
    assert verified is not operation
    assert operation.status == "in_progress" and operation.event_id is None
    assert calendar.reads == [(operation.proposal.slot.dentist_id, operation.operation_id)]


@pytest.mark.parametrize(
    "change",
    [
        {"operation_id": uuid4()},
        {"dentist_id": "bruno"},
        {"service_id": "consultation"},
        {"interval": TimeInterval(start="2026-11-19T12:15:00Z", end="2026-11-19T12:45:00Z")},
        {"interval": TimeInterval(start="2026-11-19T12:00:00Z", end="2026-11-19T13:00:00Z")},
        {"status": "cancelled"},
        {"event_id": "different_provider_event"},
    ],
)
def test_mismatched_or_cancelled_event_cannot_verify_or_replace_saved_ids(operation, event, change):
    operation = operation.model_copy(update={"event_id": event.event_id})
    changed = CalendarEvent.model_validate(event.model_dump() | change)
    calendar = ReadBackCalendar(changed)
    result = verify_booking_operation(operation, calendar)
    assert result.status == "unknown"
    assert result.operation_id == operation.operation_id
    assert result.event_id == event.event_id
    assert result.proposal == operation.proposal
    assert operation.status == "in_progress"


def test_equivalent_timezone_offsets_match_the_exact_instants(operation, event):
    equivalent = CalendarEvent.model_validate(
        event.model_dump()
        | {"interval": {"start": "2026-11-19T09:00:00-03:00", "end": "2026-11-19T09:45:00-03:00"}}
    )
    assert verify_booking_operation(operation, ReadBackCalendar(equivalent)).status == "verified"


@pytest.mark.parametrize("status", ["in_progress", "unknown", "verified"])
@pytest.mark.parametrize("read_error", [False, True])
def test_missing_or_unreadable_event_stays_unknown_and_keeps_reference(
    operation, status, read_error
):
    original = operation.model_copy(update={"status": status, "event_id": "known_event"})
    calendar = ReadBackCalendar(read_error=read_error)
    result = verify_booking_operation(original, calendar)
    assert result.status == "unknown"
    assert result.operation_id == original.operation_id
    assert result.event_id == original.event_id
    assert result.proposal == original.proposal
    assert original.status == status
    assert len(calendar.reads) == 1


def test_successful_creation_response_alone_does_not_mark_operation_verified(operation):
    calendar = MockCalendarService({"ana": []})
    created = calendar.create_event(
        operation_id=operation.operation_id, slot=operation.proposal.slot
    )
    submitted = operation.model_copy(update={"event_id": created.event_id})
    assert submitted.status == "in_progress"
    assert verify_booking_operation(submitted, calendar).status == "verified"
    assert calendar.get_busy_intervals("ana", operation.proposal.slot.interval) == [
        operation.proposal.slot.interval
    ]


def test_lost_response_is_recovered_and_repeated_verification_never_creates_another_event(
    operation,
):
    calendar = MockCalendarService(
        {"ana": []}, create_failures={operation.operation_id: "response_lost"}
    )
    with pytest.raises(CalendarWriteUnknown):
        calendar.create_event(operation_id=operation.operation_id, slot=operation.proposal.slot)
    uncertain = operation.model_copy(update={"status": "unknown"})
    verified = verify_booking_operation(uncertain, calendar)
    assert verified.status == "verified"
    assert verified.operation_id == operation.operation_id
    assert verify_booking_operation(verified, calendar) == verified
    assert uncertain.status == "unknown" and uncertain.event_id is None
    assert calendar.get_busy_intervals("ana", operation.proposal.slot.interval) == [
        operation.proposal.slot.interval
    ]


def test_failed_read_can_recover_later_using_unchanged_operation(operation, event):
    calendar = ReadBackCalendar(event, read_error=True)
    unknown = verify_booking_operation(operation, calendar)
    assert unknown.status == "unknown"
    calendar.read_error = False
    recovered = verify_booking_operation(unknown, calendar)
    assert recovered.status == "verified"
    assert recovered.operation_id == operation.operation_id
    assert recovered.proposal == operation.proposal
    assert calendar.reads == [("ana", operation.operation_id), ("ana", operation.operation_id)]


def test_demo_shows_normal_rejected_and_uncertain_operation_progress(capsys):
    from scripts.try_booking_verification import main

    main()
    output = capsys.readouterr().out
    assert "Normal creation: in_progress -> in_progress -> verified" in output
    assert "Rejected creation: in_progress -> failed" in output
    assert "Lost response: in_progress -> unknown -> verified" in output
    assert output.count("Busy intervals: 1") == 2
    assert "Busy intervals: 0" in output
