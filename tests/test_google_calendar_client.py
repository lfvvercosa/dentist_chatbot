"""Exercise guarded booking and Google's HTTP contract without credentials or network."""

import json
from uuid import uuid4

import httpx2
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
)
from app.services.calendars.google_client import GoogleCalendarService

ANA = "ana-test@group.calendar.google.com"
BRUNO = "bruno-test@group.calendar.google.com"
SLOT = AppointmentSlot(
    service_id="cleaning",
    dentist_id="ana",
    interval=TimeInterval(start="2026-12-01T11:00:00-03:00", end="2026-12-01T11:45:00-03:00"),
)


class FakeGoogle:
    def __init__(self):
        self.inserts = []
        self.patches = []
        self.event = None
        self.primary = False
        self.calendar_status = 200
        self.event_status = 200
        self.insert_status = 200
        self.patch_status = 200
        self.lose_insert_reply = False
        self.lose_readback_once = False

    def __call__(self, request):
        assert request.url.host == "www.googleapis.com"
        assert request.headers["Authorization"] == "Bearer fake-token"
        path = request.url.path
        if path == "/calendar/v3/freeBusy":
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "timeMin": "2026-12-01T14:00:00+00:00",
                "timeMax": "2026-12-01T14:45:00+00:00",
                "items": [{"id": ANA}],
            }
            return httpx2.Response(200, json={"calendars": {ANA: {"busy": []}}})
        if path == f"/calendar/v3/users/me/calendarList/{ANA}":
            assert request.method == "GET"
            return httpx2.Response(
                self.calendar_status,
                json={"id": ANA, "accessRole": "owner", "primary": self.primary},
            )
        events = f"/calendar/v3/calendars/{ANA}/events"
        if path == events:
            assert request.method == "POST"
            assert dict(request.url.params) == {"sendUpdates": "none"}
            payload = json.loads(request.content)
            self.inserts.append(payload)
            if self.insert_status in {200, 409} or self.lose_insert_reply:
                self.event = payload
            if self.lose_insert_reply:
                raise httpx2.ReadTimeout("simulated lost response")
            return httpx2.Response(self.insert_status, json=payload)
        if request.method == "PATCH":
            assert path == f"{events}/{self.event['id']}"
            assert request.headers["If-Match"] == self.event["etag"]
            assert dict(request.url.params) == {"sendUpdates": "none"}
            patch = json.loads(request.content)
            self.patches.append(patch)
            if self.patch_status == 200:
                self.event = self.event | patch | {"etag": '"new-version"'}
            return httpx2.Response(self.patch_status, json=self.event)
        assert path.startswith(f"{events}/bigsmile") and request.method == "GET"
        if self.event_status != 200:
            return httpx2.Response(self.event_status)
        if self.event is None:
            return httpx2.Response(404)
        assert path == f"{events}/{self.event['id']}"
        if self.lose_readback_once:
            self.lose_readback_once = False
            raise httpx2.ReadTimeout("simulated unreadable event")
        return httpx2.Response(200, json=self.event)


@pytest.fixture
def calendar():
    google = FakeGoogle()
    with httpx2.Client(transport=httpx2.MockTransport(google)) as http:
        yield (
            GoogleCalendarService(
                http, access_token="fake-token", test_calendars={"ana": ANA, "bruno": BRUNO}
            ),
            google,
        )


@pytest.mark.parametrize("lost_reply", [False, True])
def test_guarded_booking_reads_back_one_event_and_recovers_without_retrying(
    calendar, clinic_config, fixed_clock, lost_reply
):
    adapter, google = calendar
    google.lose_insert_reply = google.lose_readback_once = lost_reply
    service = BookingService(clinic_config, adapter, load_scheduling_config(), clock=fixed_clock)
    state = ConversationState(
        stage="ready_to_book",
        service_id="cleaning",
        dentist_preference=DentistPreference(kind="specific", dentist_id="ana"),
        date_preference=DatePreference(start_date="2026-12-01", end_date="2026-12-01"),
        time_preference=TimePreference(kind="any", start_time=None, end_time=None),
        candidate_slots=[SLOT],
        slots_checked_at=fixed_clock(),
        selected_slot=SLOT,
        booking_proposal=BookingProposal(slot=SLOT),
    )
    first = service.execute(state)
    assert first.outcome == ("unknown" if lost_reply else "verified")
    repeat = service.execute(state)
    assert repeat.outcome == "verified"
    operation = repeat.operation
    assert operation.operation_id == first.operation.operation_id
    assert operation.event_id == f"bigsmile{operation.operation_id.hex}"
    assert len(google.inserts) == 1
    payload = google.inserts[0]
    assert payload["reminders"] == {"useDefault": False}
    assert payload["transparency"] == "opaque"
    assert "attendees" not in payload
    assert payload["start"] == {"dateTime": "2026-12-01T14:00:00+00:00"}
    assert payload["end"] == {"dateTime": "2026-12-01T14:45:00+00:00"}


def test_duplicate_conflict_resolves_exact_event_and_rejects_changed_details(calendar):
    adapter, google = calendar
    operation_id = uuid4()
    google.insert_status = 409
    first = adapter.create_event(operation_id=operation_id, slot=SLOT)
    assert adapter.create_event(operation_id=operation_id, slot=SLOT) == first
    changed = SLOT.model_copy(update={"dentist_id": "bruno"})
    with pytest.raises(CalendarWriteRejected):
        adapter.create_event(operation_id=operation_id, slot=changed)
    assert len(google.inserts) == 1


@pytest.mark.parametrize("calendar_status, primary", [(404, False), (200, True)])
def test_ambiguous_lookup_or_primary_calendar_stops_creation(calendar, calendar_status, primary):
    adapter, google = calendar
    google.calendar_status = calendar_status
    google.primary = primary
    operation_id = uuid4()
    with pytest.raises(CalendarError):
        adapter.get_event(dentist_id="ana", operation_id=operation_id)
    with pytest.raises(CalendarWriteRejected):
        adapter.create_event(operation_id=operation_id, slot=SLOT)
    assert not google.inserts


@pytest.mark.parametrize(
    "status, error", [(403, CalendarWriteRejected), (503, CalendarWriteUnknown)]
)
def test_rejection_and_uncertain_failure_have_distinct_outcomes(calendar, status, error):
    adapter, google = calendar
    google.insert_status = status
    operation_id = uuid4()
    with pytest.raises(error):
        adapter.create_event(operation_id=operation_id, slot=SLOT)
    assert adapter.get_event(dentist_id="ana", operation_id=operation_id) is None
    if status == 503:
        google.event_status = 503
        with pytest.raises(CalendarWriteUnknown):
            adapter.create_event(operation_id=operation_id, slot=SLOT)
    assert len(google.inserts) == 1


@pytest.mark.parametrize(
    "status, error", [(200, None), (412, CalendarWriteRejected), (503, CalendarWriteUnknown)]
)
def test_reschedule_patches_only_times_on_the_same_google_event(calendar, status, error):
    adapter, google = calendar
    operation_id = uuid4()
    event = adapter.create_event(operation_id=operation_id, slot=SLOT)
    google.event["etag"] = '"initial-version"'
    google.patch_status = status
    target = TimeInterval(start="2026-12-01T15:00:00-03:00", end="2026-12-01T15:45:00-03:00")

    if error is None:
        adapter.reschedule_event(event, target)
    else:
        with pytest.raises(error):
            adapter.reschedule_event(event, target)

    assert google.patches == [
        {
            "start": {"dateTime": target.start.isoformat()},
            "end": {"dateTime": target.end.isoformat()},
        }
    ]
    read_back = adapter.get_event(dentist_id="ana", operation_id=operation_id)
    assert read_back == (event.model_copy(update={"interval": target}) if error is None else event)
    assert len(google.inserts) == 1


def test_reschedule_rejects_a_mismatched_google_event_before_patching(calendar):
    adapter, google = calendar
    event = adapter.create_event(operation_id=uuid4(), slot=SLOT)
    google.event["etag"] = '"initial-version"'
    google.event["attendees"] = [{"email": "guest@example.test"}]
    with pytest.raises(CalendarWriteRejected):
        adapter.reschedule_event(event, event.interval)
    assert google.patches == []
