"""Exercise Streamlit, the real setup API, and the scheduler with Google's HTTP calls stubbed."""

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from app.core.scheduling_config import load_scheduling_config
from app.main import app
from app.services.calendars.google_setup import GoogleCalendarSetup

APP = Path(__file__).parents[1] / "frontend" / "streamlit_app.py"
BASE = "/google-calendar"
CALLBACK = "http://localhost:8000/google-calendar/oauth/callback"
SESSION = {"X-Calendar-Session": "a" * 43}
OTHER_SESSION = {"X-Calendar-Session": "b" * 43}
ANA_CALENDAR = "ana-test@group.calendar.google.com"
BRUNO_CALENDAR = "bruno-test@group.calendar.google.com"
SEARCH = {"dentist_id": "ana", "service_id": "cleaning", "day": "2026-11-18", "start": "10:00"}


class FakeGoogle:
    def __init__(self):
        self.requests = []
        self.fail_busy = False

    def __call__(self, request):
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            assert request.method == "POST" and request.url.path == "/token"
            form = parse_qs(request.content.decode())
            assert form["redirect_uri"] == [CALLBACK]
            assert form["code"] == ["test-code"]
            return httpx2.Response(200, json={"access_token": "test-access", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer test-access"
        if request.url.path.endswith("/calendarList"):
            assert request.method == "GET"
            if request.url.params.get("pageToken") == "page-2":
                return httpx2.Response(
                    200, json={"items": [{"id": BRUNO_CALENDAR, "summary": "Bruno Test"}]}
                )
            return httpx2.Response(
                200,
                json={
                    "nextPageToken": "page-2",
                    "items": [
                        {"id": "owner@example.test", "summary": "Personal", "primary": True},
                        {"id": ANA_CALENDAR, "summary": "Ana Test"},
                    ],
                },
            )
        assert request.method == "POST" and request.url.path == "/calendar/v3/freeBusy"
        busy = (
            {"errors": [{"reason": "notFound"}]}
            if self.fail_busy
            else {
                "busy": [{"start": "2026-11-18T10:00:00-03:00", "end": "2026-11-18T11:00:00-03:00"}]
            }
        )
        return httpx2.Response(200, json={"calendars": {ANA_CALENDAR: busy}})


@pytest.fixture
def backend(clinic_config, fixed_clock, monkeypatch):
    google = FakeGoogle()
    with httpx2.Client(transport=httpx2.MockTransport(google)) as http:
        service = GoogleCalendarSetup(
            clinic_config,
            load_scheduling_config(),
            http,
            client_id="client",
            client_secret="secret",
            redirect_uri=CALLBACK,
            clock=fixed_clock,
        )
        monkeypatch.setattr(app.state, "google_calendar_setup", service, raising=False)
        yield TestClient(app, client=("127.0.0.1", 50000)), google


def finish_oauth(client, **params):
    return client.get(f"{BASE}/oauth/callback", params={"code": "test-code", **params})


def start_oauth(client):
    response = client.post(f"{BASE}/oauth/start", headers=SESSION)
    return parse_qs(urlsplit(response.json()["url"]).query)


def assign(client, dentist_id="ana", calendar_id=ANA_CALENDAR, headers=SESSION):
    return client.put(
        f"{BASE}/assignment",
        headers=headers,
        json={"dentist_id": dentist_id, "calendar_id": calendar_id},
    )


def test_oauth_lists_secondary_calendars_and_isolates_browser_sessions(backend):
    client, google = backend
    query = start_oauth(client)
    assert query["redirect_uri"] == [CALLBACK]
    assert query["scope"][0].split() == [
        "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
        "https://www.googleapis.com/auth/calendar.events.freebusy",
    ]
    assert finish_oauth(client, state="wrong-state").status_code == 400
    assert not google.requests

    state = query["state"][0]
    callback = finish_oauth(client, state=state)
    assert callback.status_code == 200
    assert callback.headers["Cache-Control"] == "no-store"
    assert "test-access" not in callback.text
    assert finish_oauth(client, state=state).status_code == 400
    assert len(google.requests) == 3

    result = client.get(f"{BASE}/setup", headers=SESSION).json()
    assert result["connected"] is True
    assert result["calendars"] == {ANA_CALENDAR: "Ana Test", BRUNO_CALENDAR: "Bruno Test"}
    assert "test-access" not in str(result)
    other = client.get(f"{BASE}/setup", headers=OTHER_SESSION).json()
    assert other["connected"] is False and other["calendars"] == {}
    assert assign(client, headers=OTHER_SESSION).status_code == 400
    assert assign(client, calendar_id="owner@example.test").status_code == 400
    assert assign(client).status_code == 204
    assert assign(client, dentist_id="bruno").status_code == 400
    assert client.delete(f"{BASE}/connection", headers=SESSION).status_code == 204
    assert client.get(f"{BASE}/setup", headers=SESSION).json()["connected"] is False


def test_google_busy_block_excludes_overlapping_slot_and_read_errors_stay_errors(backend):
    client, google = backend
    assert finish_oauth(client, state=start_oauth(client)["state"][0]).status_code == 200
    assert assign(client).status_code == 204

    result = client.post(f"{BASE}/preview", headers=SESSION, json=SEARCH)
    assert result.status_code == 200
    assert result.json() == {
        "busy": [{"start": "2026-11-18T13:00:00Z", "end": "2026-11-18T14:00:00Z"}],
        "slots": [],
    }
    result = client.post(f"{BASE}/preview", headers=SESSION, json={**SEARCH, "start": "11:00"})
    assert result.status_code == 200
    assert result.json()["slots"][0]["interval"] == {
        "start": "2026-11-18T14:00:00Z",
        "end": "2026-11-18T14:45:00Z",
    }

    google.fail_busy = True
    error = client.post(f"{BASE}/preview", headers=SESSION, json=SEARCH)
    assert error.status_code == 502
    assert error.json() == {"detail": "Google Calendar availability could not be checked."}


def test_streamlit_connect_assign_and_preview(backend, monkeypatch):
    client, _ = backend

    def request(method, url, **kwargs):
        kwargs.pop("timeout")
        return client.request(method, url, **kwargs)

    monkeypatch.setattr(httpx2, "request", request)
    page = AppTest.from_file(str(APP), default_timeout=10).run()
    page.switch_page("pages/1_Google_Calendar.py").run()
    next(
        button for button in page.button if button.label == "Connect Google Calendar"
    ).click().run()
    state = parse_qs(urlsplit(page.session_state.calendar_authorize_url).query)["state"][0]
    assert finish_oauth(client, state=state).status_code == 200

    next(button for button in page.button if button.label == "Refresh connection").click().run()
    page.selectbox(key="calendar_assignment_ana").select(ANA_CALENDAR).run()
    next(button for button in page.button if button.label == "Save assignment").click().run()
    page.selectbox[2].select("cleaning")
    page.date_input[0].set_value("2026-11-18")
    next(button for button in page.button if button.label == "Check availability").click().run()

    assert not page.exception and not page.error
    assert "unavailable" in page.warning[0].value
    assert any("10:00–11:00" in message.value for message in page.markdown)
