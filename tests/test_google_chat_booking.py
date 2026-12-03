"""Run Streamlit, startup wiring, OAuth, and guarded chat with external providers stubbed."""

import importlib
import json
from contextlib import contextmanager
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import State
from streamlit.testing.v1 import AppTest

from app.core.settings import Settings
from app.schemas.appointment import (
    ConfirmationUpdate,
    DatePreference,
    DatePreferenceUpdate,
    DentistPreferenceUpdate,
    ServicePreferenceUpdate,
    SlotSelectionUpdate,
    TimePreference,
    TimePreferenceUpdate,
)
from app.schemas.booking import CancellationUpdate
from app.services.calendars.google_client import GoogleCalendarService

APP = Path(__file__).parents[1] / "frontend" / "streamlit_app.py"
BASE = "/google-calendar"
CALENDARS = {name: f"{name}@group.calendar.google.com" for name in ("ana", "bruno", "carla")}
SCOPES = {
    f"https://www.googleapis.com/auth/{name}"
    for name in (
        "calendar.calendarlist.readonly",
        "calendar.events.freebusy",
        "calendar.events.owned",
    )
}
SESSION = {"X-Calendar-Session": "b" * 43}


class FakeGoogle:
    def __init__(self):
        self.scopes = SCOPES
        self.ana_role = "owner"
        self.event = None
        self.busy_reads = 0
        self.inserts = 0
        self.event_reads = 0
        self.token_grants = []
        self.refresh_status = 200
        self.deletes = 0
        self.delete_mode = "normal"
        self.fail_next_event_read = False
        self.other_events = {}
        self.list_reads = []

    def __call__(self, request):
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            grant = form["grant_type"][0]
            self.token_grants.append(grant)
            if grant == "refresh_token":
                assert form["refresh_token"] == ["test-refresh"]
                if self.refresh_status != 200:
                    return httpx2.Response(self.refresh_status, json={"error": "invalid_grant"})
            return httpx2.Response(
                200,
                json={
                    "access_token": "test-token",
                    "expires_in": 3600,
                    "scope": " ".join(self.scopes),
                    **({"refresh_token": "test-refresh"} if grant == "authorization_code" else {}),
                },
            )
        assert request.url.host == "www.googleapis.com"
        assert request.headers["Authorization"] == "Bearer test-token"
        path = request.url.path
        ana_id = CALENDARS["ana"]
        if path == "/calendar/v3/users/me/calendarList":
            return httpx2.Response(
                200,
                json={
                    "items": [
                        {
                            "id": calendar_id,
                            "summary": dentist.capitalize() + " test",
                            "accessRole": self.ana_role if dentist == "ana" else "owner",
                        }
                        for dentist, calendar_id in CALENDARS.items()
                    ]
                    + [{"id": "unconfigured@example.test", "accessRole": "owner"}]
                },
            )
        for dentist, calendar_id in CALENDARS.items():
            if path == f"/calendar/v3/users/me/calendarList/{calendar_id}":
                return httpx2.Response(200, json={"id": calendar_id, "accessRole": "owner"})
            if path == f"/calendar/v3/calendars/{calendar_id}/events" and request.method == "GET":
                page_token = request.url.params.get("pageToken")
                self.list_reads.append((dentist, page_token))
                assert request.url.params["showDeleted"] == "false"
                assert "extendedProperties(private)" in request.url.params["fields"]
                if dentist == "ana" and not page_token:
                    return httpx2.Response(
                        200,
                        json={
                            "items": [
                                {"id": "ordinary-busy-block", "status": "confirmed"},
                                {"id": "bigsmile" + "e" * 32, "status": "confirmed"},
                            ],
                            "nextPageToken": "second",
                        },
                    )
                items = self.other_events.get(dentist, [])
                if dentist == "ana" and self.event is not None:
                    items = [self.event, *items]
                return httpx2.Response(200, json={"items": items})
        if path == "/calendar/v3/freeBusy":
            assert json.loads(request.content)["items"] == [{"id": ana_id}]
            self.busy_reads += 1
            return httpx2.Response(200, json={"calendars": {ana_id: {"busy": []}}})
        events = f"/calendar/v3/calendars/{ana_id}/events"
        if path == events:
            assert request.method == "POST"
            self.inserts += 1
            self.event = json.loads(request.content)
            self.event["etag"] = '"event-version-1"'
            return httpx2.Response(200, json=self.event)

        if request.method == "DELETE":
            assert path == f"{events}/{self.event['id']}"
            assert request.headers["If-Match"] == '"event-version-1"'
            assert request.url.params["sendUpdates"] == "none"
            assert self.event["status"] == "confirmed"
            self.deletes += 1
            if self.delete_mode == "version_conflict":
                return httpx2.Response(412)
            self.event = {"id": self.event["id"], "status": "cancelled"}
            if self.delete_mode == "lost_reply":
                self.fail_next_event_read = True
                raise httpx2.ReadTimeout("simulated lost cancellation response")
            return httpx2.Response(204)

        assert path.startswith(f"{events}/bigsmile") and request.method == "GET"
        if self.event is None:
            return httpx2.Response(404)
        assert path == f"{events}/{self.event['id']}"
        self.event_reads += 1
        if self.fail_next_event_read:
            self.fail_next_event_read = False
            return httpx2.Response(503)
        return httpx2.Response(200, json=self.event)


@pytest.fixture
def run_backend(monkeypatch, fake_llm, fixed_clock):
    main = importlib.import_module("app.main")
    google = FakeGoogle()
    monkeypatch.setattr(main.app, "state", State())
    monkeypatch.setenv("GOOGLE_CALENDAR_TEST_CALENDARS", json.dumps(CALENDARS))
    monkeypatch.delenv("GOOGLE_CALENDAR_REFRESH_TOKEN_FILE", raising=False)
    monkeypatch.setattr(
        main,
        "Settings",
        lambda: Settings(
            _env_file=None,
            google_calendar_client_id="test-client",
            google_calendar_client_secret="test-secret",
        ),
    )
    monkeypatch.setattr(main, "build_claude_client", lambda _: fake_llm)
    monkeypatch.setattr(
        main,
        "httpx2",
        SimpleNamespace(
            Client=lambda **kwargs: httpx2.Client(transport=httpx2.MockTransport(google), **kwargs)
        ),
    )

    @contextmanager
    def run():
        with TestClient(main.app, client=("127.0.0.1", 50000)) as client:
            main.app.state.conversation_service._clock = fixed_clock
            main.app.state.booking_service._clock = fixed_clock
            main.app.state.google_calendar_setup._clock = fixed_clock
            yield client, google

    return run


@pytest.fixture
def backend(run_backend):
    with run_backend() as active:
        yield active


def oauth_query(url):
    return parse_qs(urlsplit(url).query)


def connect_offline(client, headers):
    query = oauth_query(client.post(f"{BASE}/oauth/start", headers=headers).json()["url"])
    assert query["access_type"] == ["offline"]
    assert "consent" in query["prompt"][0].split()
    response = client.get(
        f"{BASE}/oauth/callback", params={"state": query["state"][0], "code": "ok"}
    )
    assert response.status_code == 200
    assert "test-refresh" not in response.text


@pytest.mark.parametrize("delete_mode", ["normal", "lost_reply", "version_conflict"])
def test_streamlit_opt_in_books_once_and_guards_cancellation(
    backend, fake_llm, monkeypatch, delete_mode
):
    client, google = backend
    calendar = client.app.state.calendar_service
    assert isinstance(calendar, GoogleCalendarService)
    assert client.app.state.availability_service._calendar is calendar
    assert client.app.state.booking_service._calendar is calendar

    def request(method, url, **kwargs):
        kwargs.pop("timeout", None)
        return client.request(method, url, **kwargs)

    monkeypatch.setattr(httpx2, "request", request)
    monkeypatch.setattr(httpx2, "post", lambda url, **kwargs: request("POST", url, **kwargs))
    page = AppTest.from_file(str(APP), default_timeout=10).run()
    page.chat_input[0].set_value("A booking before OAuth").run()
    assert "connect in this tab" in page.error[0].value
    assert not fake_llm.calls

    page.switch_page("pages/1_Google_Calendar.py").run()
    next(
        button for button in page.button if button.label == "Connect Google Calendar"
    ).click().run()
    query = oauth_query(page.session_state.calendar_authorize_url)
    assert set(query["scope"][0].split()) == SCOPES
    callback = client.get(
        f"{BASE}/oauth/callback", params={"state": query["state"][0], "code": "ok"}
    )
    assert callback.status_code == 200
    next(button for button in page.button if button.label == "Refresh connection").click().run()
    assert any(caption.value == "Assigned calendar: Ana test" for caption in page.caption)
    assert all(button.label != "Save assignment" for button in page.button)
    headers = {"X-Calendar-Session": page.session_state.calendar_session}
    setup = client.get(f"{BASE}/setup", headers=headers).json()
    assert setup["assignments"] == CALENDARS
    assert set(setup["calendars"]) == set(CALENDARS.values())
    assert (
        client.put(
            f"{BASE}/assignment",
            headers=headers,
            json={"dentist_id": "ana", "calendar_id": CALENDARS["bruno"]},
        ).status_code
        == 400
    )

    page.switch_page("streamlit_app.py").run()
    fake_llm.language = "en"
    fake_llm.intent = "booking"
    fake_llm.service_update = ServicePreferenceUpdate(action="set", service_id="cleaning")
    fake_llm.dentist_update = DentistPreferenceUpdate(action="set", dentist_id="ana")
    fake_llm.date_update = DatePreferenceUpdate(
        action="set", date_range=DatePreference(start_date="2026-12-01", end_date="2026-12-01")
    )
    fake_llm.time_update = TimePreferenceUpdate(
        action="set", preference=TimePreference(kind="window", start_time="11:00", end_time="11:00")
    )
    page.chat_input[0].set_value("A cleaning with Ana December 1 at 11").run()
    assert google.busy_reads == 1 and google.inserts == 0
    assert not page.error
    prompt = fake_llm.calls[-1][0]
    context = json.loads(prompt.split("## Current backend workflow state\n", 1)[1])
    assert context["calendar"] == {"mode": "google_test", "booking_enabled": True}

    fake_llm.service_update = fake_llm.dentist_update = fake_llm.date_update = (
        fake_llm.time_update
    ) = None
    fake_llm.slot_update = SlotSelectionUpdate(action="set", option_number=1)
    page.chat_input[0].set_value("Option 1").run()
    assert google.inserts == 0
    conversation = next(iter(client.app.state.conversation_service._states.values()))
    assert conversation.stage == "awaiting_confirmation"
    fake_llm.slot_update = None
    fake_llm.confirmation_update = ConfirmationUpdate(
        action="confirm", proposal_id=conversation.booking_proposal.proposal_id
    )
    page.chat_input[0].set_value("Yes, I confirm the exact appointment").run()
    reply = page.chat_message[-1].markdown[0].value
    assert "Booking confirmed and verified" in reply
    assert google.busy_reads == 2 and google.inserts == 1 and google.event_reads == 1

    fake_llm.confirmation_update = None
    page.chat_input[0].set_value("Can you confirm it again?").run()
    assert page.chat_message[-1].markdown[0].value == reply
    assert google.inserts == 1

    google.delete_mode = delete_mode
    operation = conversation.booking_operation
    fake_llm.intent = "other"
    fake_llm.cancellation_update = CancellationUpdate(action="confirm", reference_id=uuid4())
    page.chat_input[0].set_value("Yes, cancel it").run()
    assert google.deletes == 0
    fake_llm.cancellation_update = CancellationUpdate(
        action="request", reference_id=operation.operation_id
    )
    unrelated = client.post(
        "/chat", headers=headers, json={"conversation_id": "another", "message": "Cancel"}
    )
    assert "Demo bookings found" in unrelated.json()["reply"]
    assert google.deletes == 0
    page.chat_input[0].set_value("Cancel that booking").run()
    summary = page.chat_message[-1].markdown[0].value
    assert "Do you confirm cancelling" in summary
    assert operation.reference in summary and "2026-12-01 11:00:00-03:00" in summary
    declined = conversation.cancellation_proposal.proposal_id
    fake_llm.cancellation_update = CancellationUpdate(action="decline", reference_id=declined)
    page.chat_input[0].set_value("Keep it").run()
    assert conversation.cancellation_proposal is None
    fake_llm.cancellation_update = CancellationUpdate(
        action="request", reference_id=operation.operation_id
    )
    page.chat_input[0].set_value("I changed my mind, please cancel").run()
    approved = conversation.cancellation_proposal.proposal_id
    assert approved != declined
    fake_llm.cancellation_update = CancellationUpdate(action="confirm", reference_id=declined)
    page.chat_input[0].set_value("Confirm the older request").run()
    assert google.deletes == 0
    fake_llm.cancellation_update = CancellationUpdate(action="confirm", reference_id=approved)
    page.chat_input[0].set_value("Confirm this exact cancellation").run()
    context = json.loads(fake_llm.calls[-1][0].rsplit("\n", 1)[1])["current_workflow_state"]
    assert context["cancellation_proposal"] == {
        "operation_id": str(operation.operation_id),
        "proposal_id": str(approved),
    }
    result = page.chat_message[-1].markdown[0].value
    assert google.deletes == 1 and conversation.cancellation_proposal is None

    if delete_mode == "version_conflict":
        assert "couldn’t cancel" in result
        assert conversation.booking_operation.cancellation_status == "none"
        assert google.event["status"] == "confirmed"
    else:
        if delete_mode == "lost_reply":
            assert "couldn’t verify the cancellation yet" in result
            assert conversation.stage == "cancellation_unknown"
        else:
            assert "Cancellation verified" in result
        fake_llm.cancellation_update = CancellationUpdate(
            action="request", reference_id=operation.operation_id
        )
        page.chat_input[0].set_value("Can you check the cancellation again?").run()
        result = page.chat_message[-1].markdown[0].value
        assert "Cancellation verified" in result and operation.reference in result
        assert conversation.stage == "cancelled"
        assert google.deletes == 1 and google.event["status"] == "cancelled"

    body = {"conversation_id": page.session_state.conversation_id, "message": "Confirm again"}
    assert client.post("/chat", headers=SESSION, json=body).status_code == 409
    assert client.delete(f"{BASE}/connection", headers=headers).status_code == 204
    assert client.post("/chat", headers=headers, json=body).status_code == 409
    assert google.inserts == 1


def test_recovers_existing_google_bookings_after_restart_without_duplicate_cancellation(
    run_backend, monkeypatch, tmp_path, fake_llm
):
    path = tmp_path / "private" / "google.json"
    monkeypatch.setenv("GOOGLE_CALENDAR_REFRESH_TOKEN_FILE", str(path))

    def existing_event(dentist, operation_id):
        return {
            "id": f"bigsmile{operation_id.hex}",
            "etag": '"event-version-1"',
            "status": "confirmed",
            "start": {"dateTime": "2026-12-04T14:00:00-03:00"},
            "end": {"dateTime": "2026-12-04T14:30:00-03:00"},
            "extendedProperties": {
                "private": {
                    "operation_id": str(operation_id),
                    "service_id": "consultation",
                    "dentist_id": dentist,
                }
            },
        }

    ana, bruno = uuid4(), uuid4()
    ana_reference, bruno_reference = (f"DEMO-{item.hex[:12].upper()}" for item in (ana, bruno))
    with run_backend() as (client, google):
        connect_offline(client, SESSION)
        google.event = existing_event("ana", ana)
        google.other_events["bruno"] = [existing_event("bruno", bruno)]

    with run_backend() as (client, google):
        service = client.app.state.conversation_service
        assert not service._states
        fake_llm.language = "en"

        def chat(conversation_id, message):
            response = client.post(
                "/chat",
                headers=SESSION,
                json={"conversation_id": conversation_id, "message": message},
            )
            assert response.status_code == 200
            return response.json()["reply"]

        assert (
            client.post(
                "/chat",
                headers=SESSION,
                json={"conversation_id": "list", "message": "Show bookings"},
            ).status_code
            == 409
        )
        assert google.list_reads == []
        assert client.post(f"{BASE}/oauth/restore", headers=SESSION).status_code == 204

        fake_llm.booking_lookup = True
        listing = chat("list", "Show my demo bookings")
        assert ana_reference in listing and bruno_reference in listing
        assert "Dr. Ana Souza" in listing and "Dr. Bruno Lima" in listing
        assert "ordinary-busy-block" not in listing and listing.count("DEMO-") == 2
        assert google.list_reads == [
            ("ana", None),
            ("ana", "second"),
            ("bruno", None),
            ("carla", None),
        ]
        assert google.inserts == google.deletes == 0
        listed_state = next(iter(service._states.values()))
        assert listed_state.booking_operation is None and len(listed_state.completed_bookings) == 2

        fake_llm.booking_lookup = False
        fake_llm.cancellation_update = CancellationUpdate(
            action="request", reference_id=None, booking_reference=ana_reference.lower()
        )
        summary = chat("fresh", f"Cancel {ana_reference}")
        assert "Do you confirm cancelling" in summary and ana_reference in summary
        assert "2026-12-04 14:00:00-03:00" in summary and bruno_reference not in summary
        assert google.deletes == 0
        fresh = next(
            item for item in service._states.values() if item.cancellation_proposal is not None
        )
        assert fresh.booking_operation is None and fresh.cancellation_proposal.operation_id == ana
        fake_llm.cancellation_update = CancellationUpdate(
            action="confirm", reference_id=fresh.cancellation_proposal.proposal_id
        )
        google.delete_mode = "lost_reply"
        assert "couldn’t verify" in chat("fresh", "Yes, cancel it")
        assert google.deletes == 1
        assert fresh.verified_booking(ana).cancellation_status == "unknown"

        fake_llm.cancellation_update = CancellationUpdate(
            action="request", reference_id=None, booking_reference=ana_reference
        )
        assert "Cancellation verified" in chat("list", f"Check cancellation of {ana_reference}")
        assert google.deletes == 1 and google.event["status"] == "cancelled"
        assert listed_state.verified_booking(ana).cancellation_status == "cancelled"

        fake_llm.cancellation_update = None
        fake_llm.booking_lookup = True
        remaining = chat("list", "Show demo bookings")
        assert bruno_reference in remaining and ana_reference not in remaining


def test_saved_connection_restores_after_server_restart_and_renews_in_chat(
    run_backend, monkeypatch, tmp_path, fake_llm
):
    module = importlib.import_module("app.services.calendars.google_setup")
    now = [10000.0]
    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    path = tmp_path / "private" / "google.json"
    monkeypatch.setenv("GOOGLE_CALENDAR_REFRESH_TOKEN_FILE", str(path))
    with run_backend() as (client, _):
        connect_offline(client, SESSION)
        assert S_IMODE(path.parent.stat().st_mode) == 0o700
        assert S_IMODE(path.stat().st_mode) == 0o600

    with run_backend() as (client, google):

        def request(method, url, **kwargs):
            kwargs.pop("timeout", None)
            return client.request(method, url, **kwargs)

        monkeypatch.setattr(httpx2, "request", request)
        monkeypatch.setattr(httpx2, "post", lambda url, **kwargs: request("POST", url, **kwargs))
        body = {"conversation_id": "x", "message": "Hello"}
        assert client.post("/chat", headers=SESSION, json=body).status_code == 409
        path.chmod(0o644)
        assert client.post(f"{BASE}/oauth/restore", headers=SESSION).status_code == 502
        assert google.token_grants == ["authorization_code"]
        path.chmod(0o600)
        assert client.get(f"{BASE}/setup", headers=SESSION).json()["saved_connection"] is True
        assert google.token_grants == ["authorization_code"]
        page = AppTest.from_file(str(APP), default_timeout=10).run()
        page.switch_page("pages/1_Google_Calendar.py").run()
        next(
            button for button in page.button if button.label == "Restore saved Google connection"
        ).click().run()
        assert page.success[0].value == "Google Calendar connected."
        assert google.token_grants == ["authorization_code", "refresh_token"]

        page.switch_page("streamlit_app.py").run()
        page.chat_input[0].set_value("Hello").run()
        now[0] += 3601
        page.chat_input[0].set_value("Are you open on Saturday?").run()
        assert not page.error
        assert google.token_grants == ["authorization_code", "refresh_token", "refresh_token"]
        assert [message.content for message in fake_llm.calls[-1][1]] == [
            "Hello",
            "reply 1",
            "Are you open on Saturday?",
        ]

        second = {"X-Calendar-Session": "c" * 43}
        assert client.post(f"{BASE}/oauth/restore", headers=second).status_code == 204
        page.switch_page("pages/1_Google_Calendar.py").run()
        next(button for button in page.button if button.label == "Disconnect").click().run()
        assert not path.exists()
        assert client.post("/chat", headers=second, json=body).status_code == 409
        assert not client.get(f"{BASE}/setup", headers=second).json()["saved_connection"]


def test_saved_connection_keeps_token_on_transient_error_and_forgets_invalid_grant(
    run_backend, monkeypatch, tmp_path
):
    path = tmp_path / "private" / "google.json"
    monkeypatch.setenv("GOOGLE_CALENDAR_REFRESH_TOKEN_FILE", str(path))
    with run_backend() as (client, _):
        connect_offline(client, SESSION)

    with run_backend() as (client, google):
        google.refresh_status = 503
        assert client.post(f"{BASE}/oauth/restore", headers=SESSION).status_code == 502
        assert path.exists()
        google.refresh_status = 400
        response = client.post(f"{BASE}/oauth/restore", headers=SESSION)
        assert response.status_code == 400
        assert "Connect again" in response.json()["detail"]
        assert not path.exists()
        assert not client.get(f"{BASE}/setup", headers=SESSION).json()["saved_connection"]


@pytest.mark.parametrize("blocked_by", ["scope", "calendar_owner"])
def test_write_oauth_rejects_incomplete_permission_or_calendar_access(backend, blocked_by):
    client, google = backend
    if blocked_by == "scope":
        google.scopes = {scope for scope in SCOPES if not scope.endswith(".owned")}
    else:
        google.ana_role = "writer"
    query = oauth_query(client.post(f"{BASE}/oauth/start", headers=SESSION).json()["url"])
    callback = client.get(
        f"{BASE}/oauth/callback", params={"state": query["state"][0], "code": "ok"}
    )
    assert callback.status_code == 400
    assert not client.get(f"{BASE}/setup", headers=SESSION).json()["connected"]
    assert (
        client.post(
            "/chat", headers=SESSION, json={"conversation_id": "x", "message": "Hi"}
        ).status_code
        == 409
    )
    assert google.inserts == 0
