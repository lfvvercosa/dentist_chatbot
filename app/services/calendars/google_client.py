"""Google Calendar API operations for dedicated fictional booking calendars."""

from collections.abc import Callable, Mapping
from re import fullmatch
from threading import Lock
from typing import Literal
from urllib.parse import quote
from uuid import UUID

import httpx2
from pydantic import BaseModel, Field

from app.schemas.appointment import AppointmentSlot
from app.schemas.calendar import CalendarEvent, TimeInterval
from app.services.calendars.calendar import (
    CalendarError,
    CalendarService,
    CalendarWriteRejected,
    CalendarWriteUnknown,
)

CALENDAR_API_URL = "https://www.googleapis.com/calendar/v3"
_DEFINITE_REJECTIONS = {400, 401, 403, 404, 429}


class GoogleCalendarEntry(BaseModel):
    id: str = Field(min_length=1)
    summary: str = ""
    summaryOverride: str = ""
    primary: bool = False
    deleted: bool = False
    accessRole: str = ""


class _FreeBusyCalendar(BaseModel):
    busy: list[TimeInterval]
    errors: list[dict] = Field(default_factory=list)


class _FreeBusyResult(BaseModel):
    calendars: dict[str, _FreeBusyCalendar]


def read_google_busy(
    http: httpx2.Client, token: str, calendar_id: str, window: TimeInterval
) -> list[TimeInterval]:
    try:
        response = http.post(
            f"{CALENDAR_API_URL}/freeBusy",
            json={
                "timeMin": window.start.isoformat(),
                "timeMax": window.end.isoformat(),
                "items": [{"id": calendar_id}],
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        calendar = _FreeBusyResult.model_validate(response.json()).calendars[calendar_id]
    except (httpx2.HTTPError, ValueError, KeyError) as exc:
        raise CalendarError("Google Calendar availability could not be checked.") from exc
    if calendar.errors:
        raise CalendarError("Google Calendar availability could not be checked.")
    return sorted(
        (
            TimeInterval(start=max(interval.start, window.start), end=min(interval.end, window.end))
            for interval in calendar.busy
            if interval.overlaps(window)
        ),
        key=lambda interval: (interval.start, interval.end),
    )


class _EventTime(BaseModel):
    dateTime: str


class _GoogleEventReference(BaseModel):
    id: str
    status: Literal["confirmed", "cancelled"]


class _GoogleEvent(_GoogleEventReference):
    start: _EventTime
    end: _EventTime
    etag: str | None = None
    attendees: list[dict] = Field(default_factory=list)
    attendeesOmitted: bool = False
    recurrence: list[str] = Field(default_factory=list)
    recurringEventId: str | None = None
    transparency: Literal["opaque"] = "opaque"
    extendedProperties: dict[str, dict[str, str]]

    def to_calendar_event(self, event_id: str) -> CalendarEvent:
        if self.id != event_id:
            raise ValueError("Unexpected Google event ID")
        private = self.extendedProperties["private"]
        return CalendarEvent(
            event_id=self.id,
            operation_id=private["operation_id"],
            service_id=private["service_id"],
            dentist_id=private["dentist_id"],
            interval=TimeInterval(start=self.start.dateTime, end=self.end.dateTime),
            status="active" if self.status == "confirmed" else "cancelled",
        )


class _GoogleEventPage(BaseModel):
    items: list[dict] = Field(default_factory=list)
    nextPageToken: str | None = None


class GoogleCalendarService(CalendarService):
    """Use an authorized client and an explicit dentist-to-test-calendar allowlist.

    BookingService owns approval and slot checks. This adapter binds insert attempts
    to one slot in this instance and reads the same event ID after an ambiguous result.
    """

    def __init__(
        self,
        http: httpx2.Client,
        *,
        access_token: str | Callable[[], str],
        test_calendars: Mapping[str, str],
    ):
        self._http = http
        self._get_token = access_token if callable(access_token) else lambda: access_token
        self._calendars = dict(test_calendars)
        if any(
            not value.strip() or value.lower() == "primary" for value in self._calendars.values()
        ):
            raise ValueError("Use explicit secondary test calendar IDs")
        if len(set(self._calendars.values())) != len(self._calendars):
            raise ValueError("Each dentist needs a separate Google test calendar")
        self._attempts: dict[UUID, AppointmentSlot] = {}
        self._lock = Lock()

    def _calendar_id(self, dentist_id: str) -> str:
        try:
            return self._calendars[dentist_id]
        except KeyError as exc:
            raise CalendarError("No Google test calendar is mapped to this dentist.") from exc

    def get_busy_intervals(self, dentist_id: str, window: TimeInterval) -> list[TimeInterval]:
        calendar_id = self._calendar_id(dentist_id)
        return read_google_busy(self._http, self._get_token(), calendar_id, window)

    def list_demo_events(self) -> list[CalendarEvent]:
        events = {}
        for dentist_id, calendar_id in self._calendars.items():
            self._require_owned_secondary_calendar(calendar_id)
            params = {
                "showDeleted": "false",
                "fields": "nextPageToken,items(id,status,start(dateTime),end(dateTime),"
                "transparency,extendedProperties(private),recurrence,recurringEventId)",
            }
            seen_tokens = set()
            while True:
                try:
                    response = self._request(
                        "GET", f"calendars/{quote(calendar_id, safe='')}/events", params=params
                    )
                    response.raise_for_status()
                    page = _GoogleEventPage.model_validate(response.json())
                    for item in page.items:
                        event_id = item.get("id")
                        if (
                            not isinstance(event_id, str)
                            or not fullmatch(r"bigsmile[0-9a-f]{32}", event_id)
                            or item.get("status") != "confirmed"
                        ):
                            continue
                        try:
                            record = _GoogleEvent.model_validate(item)
                            event = record.to_calendar_event(event_id)
                        except (ValueError, KeyError):
                            continue
                        if (
                            event_id != f"bigsmile{event.operation_id.hex}"
                            or event.dentist_id != dentist_id
                            or record.recurrence
                            or record.recurringEventId
                        ):
                            continue
                        events[event.operation_id] = event
                except (httpx2.HTTPError, ValueError, KeyError) as exc:
                    raise CalendarError("Google demo bookings could not be read.") from exc
                if not page.nextPageToken:
                    break
                if page.nextPageToken in seen_tokens:
                    raise CalendarError("Google returned an invalid event list.")
                seen_tokens.add(page.nextPageToken)
                params["pageToken"] = page.nextPageToken
        return sorted(
            events.values(),
            key=lambda event: (event.interval.start, event.dentist_id, event.event_id),
        )

    def _request(
        self, method: str, path: str, *, if_match: str | None = None, **kwargs
    ) -> httpx2.Response:
        headers = {"Authorization": f"Bearer {self._get_token()}"}
        if if_match is not None:
            headers["If-Match"] = if_match
        return self._http.request(
            method,
            f"{CALENDAR_API_URL}/{path}",
            headers=headers,
            **kwargs,
        )

    def _require_owned_secondary_calendar(self, calendar_id: str) -> None:
        try:
            response = self._request("GET", f"users/me/calendarList/{quote(calendar_id, safe='')}")
            response.raise_for_status()
            entry = GoogleCalendarEntry.model_validate(response.json())
        except (httpx2.HTTPError, ValueError) as exc:
            raise CalendarError("Google test calendar access could not be verified.") from exc
        if entry.id != calendar_id or entry.primary or entry.deleted or entry.accessRole != "owner":
            raise CalendarError("An owned secondary Google test calendar is required.")

    def get_event(self, *, dentist_id: str, operation_id: UUID) -> CalendarEvent | None:
        calendar_id = self._calendar_id(dentist_id)
        event_id = f"bigsmile{operation_id.hex}"
        payload = self._read_event_payload(calendar_id, event_id)
        if payload is None:
            return None
        try:
            return _GoogleEvent.model_validate(payload).to_calendar_event(event_id)
        except (ValueError, KeyError) as exc:
            raise CalendarError("Google Calendar event could not be read.") from exc

    def _read_event_payload(self, calendar_id: str, event_id: str) -> dict | None:
        try:
            response = self._request("GET", _event_path(calendar_id, event_id))
            if response.status_code == 404 or (
                response.status_code == 410
                and any(
                    error["reason"] == "deleted" for error in response.json()["error"]["errors"]
                )
            ):
                # Google's 404 can also mean the entire calendar is inaccessible.
                self._require_owned_secondary_calendar(calendar_id)
                return None
            response.raise_for_status()
            payload = response.json()
            if _GoogleEventReference.model_validate(payload).id != event_id:
                raise ValueError("Unexpected Google event ID")
            return payload
        except (httpx2.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise CalendarError("Google Calendar event could not be read.") from exc

    def _event_calendar(self, expected: CalendarEvent) -> str:
        if expected.event_id != f"bigsmile{expected.operation_id.hex}":
            raise CalendarError("The event does not have the expected Google booking reference.")
        return self._calendar_id(expected.dentist_id)

    def is_event_cancelled(self, expected: CalendarEvent) -> bool:
        calendar_id = self._event_calendar(expected)
        payload = self._read_event_payload(calendar_id, expected.event_id)
        return payload is None or payload["status"] == "cancelled"

    def cancel_event(self, expected: CalendarEvent) -> None:
        try:
            calendar_id = self._event_calendar(expected)
            self._require_owned_secondary_calendar(calendar_id)
            payload = self._read_event_payload(calendar_id, expected.event_id)
            if payload is None or payload["status"] == "cancelled":
                return
            event = _GoogleEvent.model_validate(payload)
            matches = _matches_editable_event(event, expected)
        except (CalendarError, ValueError, KeyError) as exc:
            raise CalendarWriteRejected(
                "Google could not check the event before cancelling."
            ) from exc
        if not matches:
            raise CalendarWriteRejected("Google event no longer matches the approved cancellation.")

        try:
            response = self._request(
                "DELETE",
                _event_path(calendar_id, expected.event_id),
                params={"sendUpdates": "none"},
                if_match=event.etag,
            )
            if response.status_code in (404, 410):
                return  # The caller still verifies absence with a fresh read.
            if response.status_code in _DEFINITE_REJECTIONS or response.status_code == 412:
                raise CalendarWriteRejected("Google Calendar rejected the cancellation.")
            response.raise_for_status()
        except CalendarWriteRejected:
            raise
        except (httpx2.HTTPError, CalendarError) as exc:
            raise CalendarWriteUnknown("Google Calendar cancellation is unverified.") from exc

    def reschedule_event(self, expected: CalendarEvent, target: TimeInterval) -> None:
        try:
            calendar_id = self._event_calendar(expected)
            self._require_owned_secondary_calendar(calendar_id)
            payload = self._read_event_payload(calendar_id, expected.event_id)
            event = _GoogleEvent.model_validate(payload)
            matches = _matches_editable_event(event, expected)
        except (CalendarError, ValueError, KeyError) as exc:
            raise CalendarWriteRejected(
                "Google could not check the event before moving it."
            ) from exc
        if not matches:
            raise CalendarWriteRejected("Google event no longer matches the approved move.")

        try:
            response = self._request(
                "PATCH",
                _event_path(calendar_id, expected.event_id),
                params={"sendUpdates": "none"},
                if_match=event.etag,
                json={
                    "start": {"dateTime": target.start.isoformat()},
                    "end": {"dateTime": target.end.isoformat()},
                },
            )
            if response.status_code in _DEFINITE_REJECTIONS or response.status_code == 412:
                raise CalendarWriteRejected("Google Calendar rejected the move.")
            response.raise_for_status()
        except CalendarWriteRejected:
            raise
        except (httpx2.HTTPError, CalendarError) as exc:
            raise CalendarWriteUnknown("Google Calendar move is unverified.") from exc

    def create_event(self, *, operation_id: UUID, slot: AppointmentSlot) -> CalendarEvent:
        try:
            calendar_id = self._calendar_id(slot.dentist_id)
        except CalendarError as exc:
            raise CalendarWriteRejected(str(exc)) from exc
        with self._lock:
            previous = self._attempts.get(operation_id)
            if previous is not None and previous != slot:
                raise CalendarWriteRejected(
                    "Operation reference belongs to different event details."
                )
            self._attempts[operation_id] = slot
        try:
            existing = self.get_event(dentist_id=slot.dentist_id, operation_id=operation_id)
        except CalendarError as exc:
            if previous is not None:
                raise CalendarWriteUnknown(
                    "The earlier Google Calendar write could not be verified."
                ) from exc
            raise CalendarWriteRejected(
                "Google Calendar could not check the event before writing."
            ) from exc
        if existing is not None:
            if not _matches_slot(existing, operation_id, slot):
                raise CalendarWriteRejected(
                    "Operation reference belongs to different event details."
                )
            return existing
        if previous is not None:
            raise CalendarWriteUnknown("The earlier Google Calendar write could not be verified.")

        event_id = f"bigsmile{operation_id.hex}"
        try:
            response = self._request(
                "POST",
                f"calendars/{quote(calendar_id, safe='')}/events",
                params={"sendUpdates": "none"},
                json={
                    "id": event_id,
                    "summary": "Big Smile Clinic demo appointment",
                    "start": {"dateTime": slot.interval.start.isoformat()},
                    "end": {"dateTime": slot.interval.end.isoformat()},
                    "status": "confirmed",
                    "transparency": "opaque",
                    "reminders": {"useDefault": False},
                    "extendedProperties": {
                        "private": {
                            "operation_id": str(operation_id),
                            "service_id": slot.service_id,
                            "dentist_id": slot.dentist_id,
                        }
                    },
                },
            )
            if response.status_code == 409:
                event = self.get_event(dentist_id=slot.dentist_id, operation_id=operation_id)
            elif response.status_code in _DEFINITE_REJECTIONS:
                raise CalendarWriteRejected("Google Calendar rejected the event creation.")
            else:
                response.raise_for_status()
                event = _GoogleEvent.model_validate(response.json()).to_calendar_event(event_id)
        except CalendarWriteRejected:
            raise
        except (CalendarError, httpx2.HTTPError, ValueError, KeyError) as exc:
            raise CalendarWriteUnknown("Google Calendar creation could not be verified.") from exc
        if event is None or not _matches_slot(event, operation_id, slot):
            raise CalendarWriteUnknown("Google Calendar creation could not be verified.")
        return event


def _matches_slot(event: CalendarEvent, operation_id: UUID, slot: AppointmentSlot) -> bool:
    return (
        event.operation_id == operation_id
        and event.dentist_id == slot.dentist_id
        and event.service_id == slot.service_id
        and event.interval == slot.interval
    )


def _matches_editable_event(event: _GoogleEvent, expected: CalendarEvent) -> bool:
    return (
        expected.status == "active"
        and event.to_calendar_event(expected.event_id) == expected
        and bool(event.etag)
        and not event.attendees
        and not event.attendeesOmitted
        and not event.recurrence
        and not event.recurringEventId
    )


def _event_path(calendar_id: str, event_id: str) -> str:
    return f"calendars/{quote(calendar_id, safe='')}/events/{event_id}"
