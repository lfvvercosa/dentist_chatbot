"""Guarded standalone booking: authorization, recheck, recovery, and real thread contention."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event, Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.core.scheduling_config import load_scheduling_config
from app.schemas.appointment import (
    AppointmentSlot,
    BookingProposal,
    DatePreference,
    DentistPreference,
    TimePreference,
)
from app.schemas.calendar import TimeInterval
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingService
from app.services.calendars.calendar import (
    CalendarError,
    CalendarWriteRejected,
    CalendarWriteUnknown,
    MockCalendarService,
)

ZONE = ZoneInfo("America/Sao_Paulo")
NOW = datetime(2026, 11, 19, 9, tzinfo=ZONE)


def approved_state(
    *,
    start="2026-11-20T09:00:00-03:00",
    end="2026-11-20T09:30:00-03:00",
    service="consultation",
    dentist="ana",
    proposal_id=None,
):
    slot = AppointmentSlot(
        service_id=service, dentist_id=dentist, interval=TimeInterval(start=start, end=end)
    )
    day = slot.interval.start.astimezone(ZONE).date()
    proposal = BookingProposal(proposal_id=proposal_id or uuid4(), slot=slot)
    return ConversationState(
        stage="ready_to_book",
        service_id=service,
        dentist_preference=DentistPreference(kind="specific", dentist_id=dentist),
        date_preference=DatePreference(start_date=day, end_date=day),
        time_preference=TimePreference(kind="any", start_time=None, end_time=None),
        candidate_slots=[slot],
        slots_checked_at=NOW,
        selected_slot=slot,
        booking_proposal=proposal,
    )


class RecordingCalendar(MockCalendarService):
    def __init__(self):
        super().__init__({"ana": [], "bruno": [], "carla": []})
        self.busy_reads = []
        self.creates = []
        self.event_reads = []
        self.extra_busy = []
        self.busy_error = False
        self.create_mode = None
        self.event_mode = None
        self.pause_first = False
        self.first_read = Event()
        self.release_read = Event()
        self.trace_lock = Lock()

    def get_busy_intervals(self, dentist_id, window):
        with self.trace_lock:
            self.busy_reads.append((dentist_id, window))
            pause = self.pause_first and len(self.busy_reads) == 1
        if self.busy_error:
            raise CalendarError("simulated busy read failure")
        intervals = super().get_busy_intervals(dentist_id, window) + self.extra_busy
        if pause:
            # Pause AFTER capturing an empty snapshot. Without the guard, two competing
            # writers could both act on empty snapshots and both create overlapping events.
            self.first_read.set()
            assert self.release_read.wait(5), "test did not release the first calendar read"
        return intervals

    def create_event(self, *, operation_id, slot):
        self.creates.append((operation_id, slot))
        mode, self.create_mode = self.create_mode, None
        if mode == "reject":
            raise CalendarWriteRejected("simulated write rejection")
        event = super().create_event(operation_id=operation_id, slot=slot)
        if mode == "response_lost":
            raise CalendarWriteUnknown("simulated lost response")
        if mode == "generic_error":
            raise CalendarError("simulated unclassified calendar error after writing")
        if mode == "unexpected":
            raise RuntimeError("simulated unexpected failure after writing")
        return event

    def get_event(self, *, dentist_id, operation_id):
        self.event_reads.append((dentist_id, operation_id))
        if self.event_mode == "read_error":
            raise CalendarError("simulated event read failure")
        if self.event_mode == "unexpected":
            raise RuntimeError("simulated unexpected failure during verification")
        event = super().get_event(dentist_id=dentist_id, operation_id=operation_id)
        if self.event_mode == "missing":
            return None
        if event is not None and self.event_mode == "mismatch":
            return event.model_copy(update={"service_id": "cleaning"})
        if event is not None and self.event_mode == "cancelled":
            return event.model_copy(update={"status": "cancelled"})
        if event is not None and self.event_mode == "wrong_id":
            return event.model_copy(update={"event_id": "unexpected_event_id"})
        return event


@pytest.fixture
def setup_booking(clinic_config):
    calendar = RecordingCalendar()
    clock = [NOW]
    service = BookingService(
        clinic_config, calendar, load_scheduling_config(), clock=lambda: clock[0]
    )
    return service, calendar, clock


def test_approved_booking_binds_operation_without_editing_draft_or_history(setup_booking):
    service, calendar, _ = setup_booking
    state = approved_state()
    before = state.model_dump()
    result = service.execute(state)
    assert result.outcome == "verified"
    assert result.operation.status == "verified"
    assert result.operation.event_id
    assert result.operation.proposal == state.booking_proposal
    assert calendar.busy_reads == [("ana", state.selected_slot.interval)]
    assert calendar.creates == [(result.operation.operation_id, state.selected_slot)]
    assert calendar.event_reads == [("ana", result.operation.operation_id)]
    assert state.booking_operation == result.operation
    before["booking_operation"] = result.operation.model_dump()
    assert state.model_dump() == before


@pytest.mark.parametrize(
    "stage", ["chatting", "collecting_preferences", "offering_slots", "awaiting_confirmation"]
)
def test_only_backend_ready_stage_can_execute(setup_booking, stage):
    service, calendar, _ = setup_booking
    state = approved_state().model_copy(update={"stage": stage})
    assert service.execute(state).outcome == "not_approved"
    assert calendar.busy_reads == calendar.creates == calendar.event_reads == []


@pytest.mark.parametrize(
    "change",
    [
        {"booking_proposal": None},
        {"selected_slot": None},
        {"candidate_slots": []},
        {"service_id": "cleaning"},
        {"date_preference": None},
        {"time_preference": None},
        {"dentist_preference": DentistPreference()},
    ],
)
def test_incomplete_or_unbound_approval_cannot_write(setup_booking, change):
    service, calendar, _ = setup_booking
    assert service.execute(approved_state().model_copy(update=change)).outcome == "not_approved"
    assert calendar.busy_reads == calendar.creates == []


@pytest.mark.parametrize(
    "details",
    [
        {"service": "unknown"},
        {"dentist": "carla"},
        {"end": "2026-11-20T09:45:00-03:00"},
        {"start": "2026-11-20T07:00:00-03:00", "end": "2026-11-20T07:30:00-03:00"},
        {"start": "2026-11-20T17:45:00-03:00", "end": "2026-11-20T18:15:00-03:00"},
        {"start": "2026-11-22T09:00:00-03:00", "end": "2026-11-22T09:30:00-03:00"},
        {"start": "2026-12-25T09:00:00-03:00", "end": "2026-12-25T09:30:00-03:00"},
    ],
)
def test_slot_rules_are_revalidated_before_any_calendar_read_or_write(setup_booking, details):
    service, calendar, _ = setup_booking
    result = service.execute(approved_state(**details))
    assert result.outcome == "invalid_slot"
    assert result.operation.status == "failed"
    assert calendar.busy_reads == calendar.creates == []


@pytest.mark.parametrize(
    "change",
    [
        {"dentist_preference": DentistPreference(kind="specific", dentist_id="bruno")},
        {"date_preference": DatePreference(start_date="2026-11-21", end_date="2026-11-21")},
        {"time_preference": TimePreference(kind="window", start_time="10:00", end_time="11:00")},
    ],
)
def test_slot_must_still_match_current_preferences(setup_booking, change):
    service, calendar, _ = setup_booking
    assert service.execute(approved_state().model_copy(update=change)).outcome == "invalid_slot"
    assert calendar.busy_reads == calendar.creates == []


def test_any_dentist_recheck_reads_only_the_selected_dentist(setup_booking):
    service, calendar, _ = setup_booking
    state = approved_state(dentist="bruno").model_copy(
        update={"dentist_preference": DentistPreference(kind="any")}
    )
    assert service.execute(state).outcome == "verified"
    assert [dentist for dentist, _ in calendar.busy_reads] == ["bruno"]


def test_busy_slot_requires_fresh_proposal_even_if_later_free(setup_booking):
    service, calendar, _ = setup_booking
    state = approved_state()
    calendar.extra_busy = [state.selected_slot.interval]
    blocked = service.execute(state)
    assert blocked.outcome == "slot_unavailable" and blocked.operation.status == "failed"
    assert calendar.creates == []
    calendar.extra_busy = []
    assert service.execute(state).outcome == "failed"
    assert calendar.creates == []
    fresh = approved_state()
    assert service.execute(fresh).outcome == "verified"
    assert len(calendar.creates) == 1


def test_touching_busy_boundaries_allow_the_exact_slot(setup_booking):
    service, calendar, _ = setup_booking
    calendar.extra_busy = [
        TimeInterval(start="2026-11-20T08:30:00-03:00", end="2026-11-20T09:00:00-03:00"),
        TimeInterval(start="2026-11-20T09:30:00-03:00", end="2026-11-20T10:00:00-03:00"),
    ]
    assert service.execute(approved_state()).outcome == "verified"


def test_busy_read_failure_is_not_empty_availability(setup_booking):
    service, calendar, _ = setup_booking
    calendar.busy_error = True
    result = service.execute(approved_state())
    assert result.outcome == "read_error" and result.operation.status == "failed"
    assert calendar.creates == calendar.event_reads == []


@pytest.mark.parametrize(
    "clock_value",
    [
        datetime(2026, 11, 20, 9, tzinfo=ZONE),
        datetime(2026, 11, 20, 8),
    ],
)
def test_elapsed_slot_or_naive_clock_prevents_creation(setup_booking, clock_value):
    service, calendar, clock = setup_booking
    clock[0] = clock_value
    assert service.execute(approved_state()).outcome == "invalid_slot"
    assert calendar.busy_reads == calendar.creates == []


def test_verified_repeat_returns_known_result_even_after_slot_time(setup_booking):
    service, calendar, clock = setup_booking
    state = approved_state()
    first = service.execute(state)
    counts = (len(calendar.busy_reads), len(calendar.creates), len(calendar.event_reads))
    clock[0] = datetime(2026, 11, 21, 9, tzinfo=ZONE)
    assert service.execute(state) == first
    assert counts == (len(calendar.busy_reads), len(calendar.creates), len(calendar.event_reads))


def test_definite_write_rejection_is_terminal_for_that_proposal(setup_booking):
    service, calendar, _ = setup_booking
    state = approved_state()
    calendar.create_mode = "reject"
    first = service.execute(state)
    assert first.outcome == "failed"
    assert service.execute(state) == first
    assert len(calendar.creates) == 1 and calendar.event_reads == []


@pytest.mark.parametrize("mode", ["response_lost", "generic_error"])
def test_lost_response_is_reconciled_with_same_operation_without_second_write(setup_booking, mode):
    service, calendar, _ = setup_booking
    calendar.create_mode = mode
    state = approved_state()
    result = service.execute(state)
    assert result.outcome == "verified"
    assert calendar.creates == [(result.operation.operation_id, state.selected_slot)]
    assert calendar.event_reads == [("ana", result.operation.operation_id)]
    assert service.execute(state) == result
    assert len(calendar.creates) == 1


@pytest.mark.parametrize(
    "event_mode", ["read_error", "missing", "mismatch", "cancelled", "wrong_id"]
)
def test_unknown_outcome_only_reconciles_never_recreates_and_can_recover_later(
    setup_booking, event_mode
):
    service, calendar, clock = setup_booking
    state = approved_state()
    calendar.event_mode = event_mode
    first = service.execute(state)
    assert first.outcome == "unknown" and first.operation.event_id
    second = service.execute(state)
    assert second.operation == first.operation
    assert len(calendar.busy_reads) == len(calendar.creates) == 1
    calendar.event_mode = None
    clock[0] = datetime(2026, 11, 21, 9, tzinfo=ZONE)
    recovered = service.execute(state)
    assert recovered.outcome == "verified"
    assert recovered.operation.operation_id == first.operation.operation_id
    assert len(calendar.creates) == 1


@pytest.mark.parametrize("where", ["create", "verify"])
def test_unexpected_exception_after_write_preserves_operation_for_read_only_recovery(
    setup_booking, where
):
    service, calendar, _ = setup_booking
    state = approved_state()
    if where == "create":
        calendar.create_mode = "unexpected"
    else:
        calendar.event_mode = "unexpected"
    with pytest.raises(RuntimeError):
        service.execute(state)
    calendar.event_mode = None
    recovered = service.execute(state)
    assert recovered.outcome == "verified"
    assert calendar.creates == [(recovered.operation.operation_id, state.selected_slot)]


@pytest.mark.parametrize("dentist", ["ana", "bruno"])
def test_proposal_id_cannot_be_reused_for_changed_details(setup_booking, dentist):
    service, calendar, _ = setup_booking
    original = approved_state()
    assert service.execute(original).outcome == "verified"
    changed = approved_state(
        start="2026-11-20T10:00:00-03:00",
        end="2026-11-20T10:30:00-03:00",
        dentist=dentist,
        proposal_id=original.booking_proposal.proposal_id,
    )
    assert service.execute(changed).outcome == "not_approved"
    assert len(calendar.creates) == 1


@pytest.mark.parametrize("same_proposal", [False, True])
def test_competing_threads_share_dentist_guard(setup_booking, same_proposal):
    service, calendar, _ = setup_booking
    first = approved_state()
    second = (
        first
        if same_proposal
        else approved_state(start="2026-11-20T09:15:00-03:00", end="2026-11-20T09:45:00-03:00")
    )
    calendar.pause_first = True
    second_started = Event()

    def execute_second():
        second_started.set()
        return service.execute(second)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_call = pool.submit(service.execute, first)
        try:
            assert calendar.first_read.wait(5)
            second_call = pool.submit(execute_second)
            assert second_started.wait(5)
        finally:
            calendar.release_read.set()
        one, two = first_call.result(timeout=5), second_call.result(timeout=5)
    assert one.outcome == "verified"
    assert two.outcome == ("verified" if same_proposal else "slot_unavailable")
    assert len(calendar.creates) == 1
    if same_proposal:
        assert one.operation == two.operation


def test_other_dentist_can_finish_while_first_dentist_is_waiting(setup_booking):
    service, calendar, _ = setup_booking
    calendar.pause_first = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.execute, approved_state())
        try:
            assert calendar.first_read.wait(5)
            other = pool.submit(service.execute, approved_state(dentist="bruno"))
            assert other.result(timeout=5).outcome == "verified"
        finally:
            calendar.release_read.set()
        assert first.result(timeout=5).outcome == "verified"
    assert len(calendar.creates) == 2


def test_clock_is_fresh_after_guard_wait_and_again_after_busy_read(setup_booking):
    service, calendar, clock = setup_booking
    calendar.pause_first = True
    second_started = Event()

    def execute_second():
        second_started.set()
        return service.execute(approved_state())

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.execute, approved_state())
        try:
            assert calendar.first_read.wait(5)
            second = pool.submit(execute_second)
            assert second_started.wait(5)
            clock[0] = datetime(2026, 11, 20, 9, tzinfo=ZONE)
        finally:
            calendar.release_read.set()
        assert first.result(timeout=5).outcome == "invalid_slot"
        assert second.result(timeout=5).outcome == "invalid_slot"
    assert len(calendar.busy_reads) == 1
    assert calendar.creates == []


def test_unknown_dentist_does_not_enter_calendar_or_register_operation(setup_booking):
    service, calendar, _ = setup_booking
    result = service.execute(approved_state(dentist="unknown"))
    assert result.outcome == "invalid_slot" and result.operation is None
    assert calendar.busy_reads == calendar.creates == []


def test_exact_off_grid_selection_remains_valid_for_its_exact_preference(setup_booking):
    service, _, _ = setup_booking
    state = approved_state(start="2026-11-20T09:07:00-03:00", end="2026-11-20T09:37:00-03:00")
    state.time_preference = TimePreference(kind="window", start_time="09:07", end_time="09:07")
    assert service.execute(state).outcome == "verified"


def test_demo_runs_guarded_booking_outside_chat_and_leaves_one_event(capsys):
    from scripts.try_guarded_booking import main

    main()
    output = capsys.readouterr().out
    assert "Pending summary: not_approved" in output
    assert "Approved summary: verified" in output
    assert "Repeated execution: verified; same operation: True" in output
    assert "Competing summary for the occupied slot: slot_unavailable" in output
    assert "Busy intervals in selected slot: 1" in output
