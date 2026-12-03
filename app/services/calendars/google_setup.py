"""Local Google authorization, calendar setup, and availability preview."""

import json
import secrets
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx2
from pydantic import BaseModel, Field

from app.core.clinic_config import ClinicConfig, Weekday
from app.core.scheduling_config import SchedulingConfig
from app.schemas.appointment import DatePreference, DentistPreference, TimePreference
from app.schemas.calendar import TimeInterval
from app.services.calendars.calendar import CalendarError, MockCalendarService
from app.services.calendars.google_client import (
    CALENDAR_API_URL,
    GoogleCalendarEntry,
    read_google_busy,
)
from app.services.calendars.google_refresh_token import GoogleRefreshTokenStore
from app.services.scheduling.availability import AvailabilityService

_SCOPE_PREFIX = "https://www.googleapis.com/auth/"
_READ_SCOPES = (
    _SCOPE_PREFIX + "calendar.calendarlist.readonly",
    _SCOPE_PREFIX + "calendar.events.freebusy",
)
_WRITE_SCOPE = _SCOPE_PREFIX + "calendar.events.owned"
_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"


class CalendarSetupError(ValueError):
    """The setup session or preview inputs need attention before another provider call."""


class _Token(BaseModel):
    access_token: str = Field(min_length=1, repr=False)
    expires_in: int = Field(gt=0)
    scope: str | None = None
    refresh_token: str | None = Field(default=None, min_length=1, repr=False)


class _CalendarPage(BaseModel):
    items: list[GoogleCalendarEntry] = Field(default_factory=list)
    nextPageToken: str | None = None


@dataclass
class _Authorization:
    access_token: str = field(repr=False)
    expires_at: float
    calendars: dict[str, str]


@dataclass
class _Session:
    state: str | None
    state_expires_at: float
    assignments: dict[str, str] = field(default_factory=dict)
    authorization: _Authorization | None = field(default=None, repr=False)


class GoogleCalendarSetup:
    """Own per-browser sessions and an optional saved local test-calendar authorization."""

    def __init__(
        self,
        clinic: ClinicConfig,
        scheduling: SchedulingConfig,
        http: httpx2.Client,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        test_calendars: Mapping[str, str] | None = None,
        refresh_token_file: Path | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._clinic = clinic
        self._scheduling = scheduling
        self._zone = ZoneInfo(clinic.timezone)
        self._http = http
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._test_calendars = dict(test_calendars or {})
        if self._test_calendars and self._test_calendars.keys() != {d.id for d in clinic.dentists}:
            raise ValueError("Configure a dedicated Google test calendar for each clinic dentist.")
        self._store = None
        if refresh_token_file is not None:
            if not self.booking_enabled:
                raise ValueError(
                    "A saved Google connection requires the dedicated test-calendar map."
                )
            binding = json.dumps([client_id, self._test_calendars], sort_keys=True).encode()
            self._store = GoogleRefreshTokenStore(refresh_token_file, sha256(binding).hexdigest())
        self._saved_authorization: _Authorization | None = None
        self._scopes = (*_READ_SCOPES, _WRITE_SCOPE) if self.booking_enabled else _READ_SCOPES
        self._clock = clock
        self._lock = Lock()
        self._sessions: dict[str, _Session] = {}
        self._booking_session: ContextVar[str | None] = ContextVar(
            "google_booking_session", default=None
        )

    @property
    def booking_enabled(self) -> bool:
        return bool(self._test_calendars)

    def start(self, session_id: str) -> str:
        state = secrets.token_urlsafe(32)
        with self._lock:
            previous = self._sessions.get(session_id)
            assignments = previous.assignments if previous else {}
            self._sessions[session_id] = _Session(state, monotonic() + 600, dict(assignments))
        query = {
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": " ".join(self._scopes),
            "state": state,
            "prompt": "select_account",
        }
        if self._store is not None:
            query.update(access_type="offline", prompt="select_account consent")
        return _AUTH_URL + "?" + urlencode(query)

    def finish(self, state: str, code: str | None) -> None:
        with self._lock:
            match = next(
                (
                    (session_id, session)
                    for session_id, session in self._sessions.items()
                    if session.state == state and session.state_expires_at > monotonic()
                ),
                None,
            )
            if match is None:
                raise CalendarSetupError("This Google sign-in has expired. Start again.")
            session_id, session = match
            session.state = None  # Consume the state before any I/O.
        if not code:
            raise CalendarSetupError("Google access was cancelled. Start again in Streamlit.")
        token = self._exchange_token(
            "authorization_code", code=code, redirect_uri=self._redirect_uri
        )
        authorization = self._authorization(token)
        with self._lock:
            if self._sessions.get(session_id) is not session:
                raise CalendarSetupError("This Google sign-in has expired. Start again.")
            if self._store is not None:
                if not token.refresh_token:
                    raise CalendarSetupError(
                        "Google did not provide offline access. Connect again."
                    )
                self._store.write(token.refresh_token)
                self._clear_saved_authorization()
                self._saved_authorization = authorization
            session.authorization = authorization
            if self.booking_enabled:
                session.assignments = dict(self._test_calendars)
            else:
                session.assignments = {
                    dentist_id: calendar_id
                    for dentist_id, calendar_id in session.assignments.items()
                    if calendar_id in authorization.calendars
                }

    def restore(self, session_id: str) -> None:
        with self._lock:
            if self._store is None:
                raise CalendarSetupError("Saved Google connections are disabled.")
            authorization = self._saved_authorization
            if authorization is None or authorization.expires_at <= monotonic():
                authorization = self._renew_saved()
            self._sessions[session_id] = _Session(
                None, 0, dict(self._test_calendars), authorization
            )

    def _exchange_token(self, grant_type: str, **fields: str) -> _Token:
        renewing = grant_type == "refresh_token"
        try:
            response = self._http.post(
                _TOKEN_URL,
                data={
                    "grant_type": grant_type,
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    **fields,
                },
            )
            if renewing and response.status_code == 400:
                error = response.json()
                if isinstance(error, dict) and error.get("error") == "invalid_grant":
                    raise CalendarSetupError("The saved Google access expired. Connect again.")
            response.raise_for_status()
            return _Token.model_validate(response.json())
        except CalendarSetupError:
            raise
        except (httpx2.HTTPError, ValueError):
            message = (
                "Google access could not be renewed. Try again."
                if renewing
                else "Google sign-in failed. Start again in Streamlit."
            )
            raise CalendarError(message) from None

    def _authorization(self, token: _Token) -> _Authorization:
        if token.scope is not None and not set(self._scopes).issubset(token.scope.split()):
            raise CalendarSetupError(
                "Approve all requested Google Calendar permissions and try again."
            )
        expires_at = monotonic() + token.expires_in
        calendars = self._list_calendars(token.access_token)
        if self.booking_enabled and not set(self._test_calendars.values()).issubset(calendars):
            raise CalendarSetupError(
                "Sign in as the owner of all configured Google test calendars."
            )
        return _Authorization(token.access_token, expires_at, calendars)

    def _renew_saved(self) -> _Authorization:
        # The caller holds the setup lock, so concurrent turns share a single refresh.
        store = self._store
        if store is None or (refresh_token := store.read()) is None:
            self._clear_saved_authorization()
            raise CalendarSetupError("There is no saved Google connection. Connect again.")
        try:
            token = self._exchange_token("refresh_token", refresh_token=refresh_token)
            authorization = self._authorization(token)
        except CalendarSetupError:
            store.clear()
            self._clear_saved_authorization()
            raise
        if token.refresh_token and token.refresh_token != refresh_token:
            store.write(token.refresh_token)
        previous = self._saved_authorization
        if previous is not None:
            for session in self._sessions.values():
                if session.authorization is previous:
                    session.authorization = authorization
        self._saved_authorization = authorization
        return authorization

    def _clear_saved_authorization(self) -> None:
        if self._saved_authorization is not None:
            for session in self._sessions.values():
                if session.authorization is self._saved_authorization:
                    session.authorization = None
            self._saved_authorization = None

    @contextmanager
    def booking_chat(self, session_id: str) -> Generator[None, None, None]:
        """Bind the Google credentials for this synchronous chat turn."""
        with self._lock:
            if not self.booking_enabled or self._connected(session_id) is None:
                raise CalendarSetupError("Connect Google Calendar in this tab to test booking.")
        context = self._booking_session.set(session_id)
        try:
            yield
        finally:
            self._booking_session.reset(context)

    def booking_token(self) -> str:
        session_id = self._booking_session.get()
        with self._lock:
            session = self._connected(session_id) if session_id is not None else None
            if session is None or session.authorization is None:
                raise CalendarError("Google test booking authorization is unavailable.")
            return session.authorization.access_token

    def disconnect(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if (
                self._store is not None
                and self._saved_authorization is not None
                and session is not None
                and session.authorization is self._saved_authorization
            ):
                self._store.clear()
                self._clear_saved_authorization()
            self._sessions.pop(session_id, None)

    def _connected(self, session_id: str) -> _Session | None:
        session = self._sessions.get(session_id)
        if session is None or session.authorization is None:
            return None
        if session.authorization.expires_at <= monotonic():
            if session.authorization is not self._saved_authorization:
                session.authorization = None
                return None
            try:
                self._renew_saved()
            except CalendarSetupError:
                return None
        return session

    def details(self, session_id: str) -> dict:
        with self._lock:
            session = self._connected(session_id)
            calendars = dict(session.authorization.calendars) if session else {}
            assignments = dict(session.assignments) if session else {}
            can_restore = (
                session is None and self._store is not None and self._store.read() is not None
            )
        today = self._clock().astimezone(self._zone).date()
        return {
            "connected": session is not None,
            "saved_connection": can_restore,
            "booking_enabled": self.booking_enabled,
            "calendars": calendars,
            "assignments": assignments,
            "dentists": {dentist.id: dentist.name for dentist in self._clinic.dentists},
            "services": [
                {"id": item.id, "name": item.name, "dentist_ids": item.dentist_ids}
                for item in self._clinic.services
            ],
            "timezone": self._clinic.timezone,
            "today": today,
            "last_date": today + timedelta(days=self._scheduling.search_horizon_days - 1),
        }

    def assign(self, session_id: str, dentist_id: str, calendar_id: str | None) -> None:
        if self.booking_enabled:
            raise CalendarSetupError(
                "Google test booking uses the configured calendar assignments."
            )
        with self._lock:
            session = self._connected(session_id)
            if session is None:
                raise CalendarSetupError("Connect Google Calendar first.")
            if dentist_id not in {dentist.id for dentist in self._clinic.dentists}:
                raise CalendarSetupError("Choose a configured dentist.")
            if calendar_id is None:
                session.assignments.pop(dentist_id, None)
                return
            if calendar_id not in session.authorization.calendars:
                raise CalendarSetupError("Choose a secondary calendar from the connected account.")
            if any(
                other != dentist_id and assigned == calendar_id
                for other, assigned in session.assignments.items()
            ):
                raise CalendarSetupError("This calendar is already assigned to another dentist.")
            session.assignments[dentist_id] = calendar_id

    def preview(
        self, session_id: str, dentist_id: str, service_id: str, day: date, start: time
    ) -> dict:
        with self._lock:
            session = self._connected(session_id)
            if session is None or session.authorization is None:
                raise CalendarSetupError("Connect Google Calendar first.")
            calendar_id = session.assignments.get(dentist_id)
            token = session.authorization.access_token
        if calendar_id is None:
            raise CalendarSetupError("Assign a calendar to this dentist first.")
        if not any(
            item.id == service_id and dentist_id in item.dentist_ids
            for item in self._clinic.services
        ):
            raise CalendarSetupError("Choose a service offered by this dentist.")
        now = self._clock().astimezone(self._zone)
        if not 0 <= (day - now.date()).days < self._scheduling.search_horizon_days:
            raise CalendarSetupError("Choose a date within the scheduling window.")
        hours = self._clinic.opening_hours.get(tuple(Weekday)[day.weekday()])
        if hours is None:
            raise CalendarSetupError("The clinic is closed on that date.")
        if start.tzinfo is not None:
            raise CalendarSetupError("Choose a start time in the clinic timezone.")
        window = TimeInterval(
            start=datetime.combine(day, hours.open, self._zone),
            end=datetime.combine(day, hours.close, self._zone),
        )
        busy = read_google_busy(self._http, token, calendar_id, window)
        # Feed the same Google snapshot shown to the user through the normal slot rules.
        snapshot = MockCalendarService({dentist_id: busy})
        slots = AvailabilityService(self._clinic, snapshot, self._scheduling).find_slots(
            service_id=service_id,
            dentist=DentistPreference(kind="specific", dentist_id=dentist_id),
            dates=DatePreference(start_date=day, end_date=day),
            time_preference=TimePreference(kind="window", start_time=start, end_time=start),
            now=now,
        )
        return {"busy": busy, "slots": slots}

    def _list_calendars(self, token: str) -> dict[str, str]:
        calendars = {}
        page_token = None
        seen_tokens = set()
        while True:
            try:
                response = self._http.get(
                    f"{CALENDAR_API_URL}/users/me/calendarList",
                    params={"pageToken": page_token} if page_token else None,
                    headers={"Authorization": f"Bearer {token}"},
                )
                response.raise_for_status()
                page = _CalendarPage.model_validate(response.json())
            except (httpx2.HTTPError, ValueError) as exc:
                raise CalendarError("Google Calendar could not list calendars.") from exc
            for item in page.items:
                if not item.primary and not item.deleted and item.id != "primary":
                    if self.booking_enabled and (
                        item.id not in self._test_calendars.values() or item.accessRole != "owner"
                    ):
                        continue
                    calendars[item.id] = item.summaryOverride or item.summary or item.id
            page_token = page.nextPageToken
            if not page_token:
                return calendars
            if page_token in seen_tokens:
                raise CalendarError("Google Calendar returned an invalid calendar list.")
            seen_tokens.add(page_token)
