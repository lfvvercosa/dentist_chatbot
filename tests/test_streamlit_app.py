"""Chat page tests. AppTest runs the Streamlit script in memory (no browser, no server);
httpx2.post is replaced by a fake, so no request leaves the process."""

from pathlib import Path

import httpx2
import pytest
from streamlit.testing.v1 import AppTest

APP_PATH = str(Path(__file__).parents[1] / "frontend" / "streamlit_app.py")


class FakeBackend:
    """Stands in for POST /chat: records each JSON body and answers "reply 1", "reply 2", ...
    Set `status` to make it answer with an HTTP error instead."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.timeouts: list[float | None] = []
        self.status = 200

    def post(self, url: str, json: dict, timeout: float | None) -> httpx2.Response:
        self.bodies.append(json)
        self.timeouts.append(timeout)
        request = httpx2.Request("POST", url)
        if self.status != 200:
            return httpx2.Response(self.status, request=request)
        return httpx2.Response(200, json={"reply": f"reply {len(self.bodies)}"}, request=request)


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    fake = FakeBackend()
    monkeypatch.setattr(httpx2, "post", fake.post)
    return fake


def send(at: AppTest, text: str) -> AppTest:
    return at.chat_input[0].set_value(text).run()


def test_sends_only_conversation_id_and_new_message(backend):
    at = AppTest.from_file(APP_PATH).run()
    send(at, "Hi")
    send(at, "Are you open on Saturday?")

    conversation_id = at.session_state.conversation_id
    # Only the id and the new message: the server keeps the history.
    assert backend.bodies == [
        {"conversation_id": conversation_id, "message": "Hi"},
        {"conversation_id": conversation_id, "message": "Are you open on Saturday?"},
    ]
    assert [m.markdown[0].value for m in at.chat_message] == [
        "Hi",
        "reply 1",
        "Are you open on Saturday?",
        "reply 2",
    ]


def test_new_conversation_uses_a_new_id_and_clears_the_chat(backend):
    at = AppTest.from_file(APP_PATH).run()
    send(at, "Hi")
    first_id = at.session_state.conversation_id

    at.sidebar.button[0].click().run()
    assert len(at.chat_message) == 0

    send(at, "Hello again")
    assert backend.bodies[1]["conversation_id"] != first_id


def test_failed_reply_shows_an_error_and_is_not_kept(backend):
    backend.status = 503
    at = AppTest.from_file(APP_PATH).run()
    send(at, "Hi")

    assert "HTTP 503" in at.error[0].value
    assert at.session_state.messages == []


def test_chat_requests_wait_without_a_timeout(backend):
    at = AppTest.from_file(APP_PATH).run()
    send(at, "Hi")
    send(at, "Continue")
    assert backend.timeouts == [None, None]
    assert backend.bodies[0]["conversation_id"] == backend.bodies[1]["conversation_id"]
    assert [message["content"] for message in at.session_state.messages] == [
        "Hi",
        "reply 1",
        "Continue",
        "reply 2",
    ]
    assert not at.exception


def test_demo_patient_stays_selected_across_new_conversations(monkeypatch, backend):
    session_token = "s" * 43
    profile = {"patient_id": "01234567-f966-46ad-b7d3-cbe11dcef4a0", "display_name": "Lia Demo"}
    other_profile = {
        "patient_id": "87654321-f966-46ad-b7d3-cbe11dcef4a0",
        "display_name": "Lia Demo",
    }
    chat_headers = []
    appointment_headers = []

    def post(url, json, timeout, headers=None):
        if url.endswith("/demo-patients"):
            return httpx2.Response(
                201,
                json={**profile, "session_token": session_token},
                request=httpx2.Request("POST", url),
            )
        chat_headers.append(headers)
        return backend.post(url, json, timeout)

    def get(url, timeout, headers=None):
        if url.endswith("/demo-patients"):
            return httpx2.Response(
                200, json=[profile, other_profile], request=httpx2.Request("GET", url)
            )
        if url.endswith("/demo-patients/me"):
            assert headers == {"X-Patient-Session": session_token}
            return httpx2.Response(200, json=profile, request=httpx2.Request("GET", url))
        assert url.endswith("/demo-patients/appointments")
        appointment_headers.append(headers)
        return httpx2.Response(
            200,
            json=[{"reference": "DEMO-EXAMPLE", "status": "verified"}],
            request=httpx2.Request("GET", url),
        )

    monkeypatch.setattr(httpx2, "post", post)
    monkeypatch.setattr(httpx2, "get", get)
    at = AppTest.from_file(APP_PATH).run()
    at.sidebar.text_input[0].set_value("Lia Demo")
    next(button for button in at.sidebar.button if button.label == "Create profile").click().run()
    send(at, "Hi")
    first_id = at.session_state.conversation_id
    at.sidebar.button[0].click().run()
    send(at, "I want a cleaning")
    next(
        button for button in at.sidebar.button if button.label == "View appointments"
    ).click().run()

    assert at.session_state.conversation_id != first_id
    assert chat_headers == [{"X-Patient-Session": session_token}] * 2
    assert appointment_headers == [{"X-Patient-Session": session_token}]
    assert at.dataframe[0].value.iloc[0]["reference"] == "DEMO-EXAMPLE"

    at.sidebar.checkbox[0].check().run()
    assert at.get("code")
    next(
        button for button in at.sidebar.button if button.label == "Continue as guest"
    ).click().run()
    at.session_state["demo_patient_tab"] = "Existing profile"
    at.run()
    assert at.sidebar.selectbox[0].options == ["Lia Demo · 01234567", "Lia Demo · 87654321"]
    at.sidebar.selectbox[0].set_value(other_profile)
    at.sidebar.text_input[0].set_value(session_token)
    next(button for button in at.sidebar.button if button.label == "Open profile").click().run()
    assert at.sidebar.error[0].value == "That recovery code belongs to a different profile."
    at.sidebar.selectbox[0].set_value(profile)
    at.sidebar.text_input[0].set_value(session_token)
    next(button for button in at.sidebar.button if button.label == "Open profile").click().run()
    assert at.session_state.demo_patient == {**profile, "session_token": session_token}
    send(at, "Hello again")
    assert chat_headers == [{"X-Patient-Session": session_token}] * 3
    assert not at.exception
