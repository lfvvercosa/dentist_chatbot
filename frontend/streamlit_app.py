"""Chat page: a thin client of the FastAPI backend. Run with:
uv run streamlit run frontend/streamlit_app.py

It displays messages and calls POST /chat. The server keeps the conversation history.
The optional Google setup session is sent as a header to the same local backend.
"""

import os
import uuid

import httpx2
import streamlit as st

API_URL = os.environ.get("CHAT_API_URL", "http://localhost:8000")
MAX_MESSAGE_CHARS = 2000  # same limit as ChatRequest; avoids a confusing 422


def start_new_conversation() -> None:
    st.session_state.conversation_id = uuid.uuid4().hex
    # Display copy only. The history Claude sees lives on the server.
    st.session_state.messages = []


def ask_backend(conversation_id: str, message: str) -> str:
    headers = {}
    if session_id := st.session_state.get("calendar_session"):
        headers["X-Calendar-Session"] = session_id
    if patient := st.session_state.get("demo_patient"):
        headers["X-Patient-Session"] = patient["session_token"]
    response = httpx2.post(
        f"{API_URL}/chat",
        json={"conversation_id": conversation_id, "message": message},
        timeout=None,  # Keep the request open while the API is paused in the debugger.
        **({"headers": headers} if headers else {}),
    )
    response.raise_for_status()
    return response.json()["reply"]


def use_demo_patient(profile: dict[str, str]) -> None:
    st.session_state.demo_patient = profile
    start_new_conversation()
    st.rerun()


def render_demo_patient() -> None:
    with st.expander("Demo patient"):
        patient = st.session_state.get("demo_patient")
        try:
            if patient is None:
                new_profile, existing_profile = st.tabs(
                    ["New profile", "Existing profile"], key="demo_patient_tab", on_change="rerun"
                )
                if new_profile.open:
                    with new_profile:
                        render_new_demo_patient()
                if existing_profile.open:
                    with existing_profile:
                        render_existing_demo_patient()
                return

            st.text(patient["display_name"])
            if patient_id := patient.get("patient_id"):
                st.caption(f"Profile ID: {patient_id[:8]}")
            if st.checkbox("Show recovery code"):
                st.code(patient["session_token"], language=None)
                st.caption("Save this code to reopen your profile in another tab.")
            if st.button("View appointments"):
                response = httpx2.get(
                    f"{API_URL}/demo-patients/appointments",
                    headers={"X-Patient-Session": patient["session_token"]},
                    timeout=None,
                )
                response.raise_for_status()
                appointments = response.json()
                if appointments:
                    st.dataframe(appointments, hide_index=True)
                else:
                    st.write("No verified appointments yet.")
            if st.button("Continue as guest"):
                del st.session_state.demo_patient
                start_new_conversation()
                st.rerun()
        except httpx2.RequestError:
            st.error("Could not reach the demo patient service.")
        except httpx2.HTTPStatusError as exc:
            if exc.response.status_code == 503:
                st.error("Demo patient storage is unavailable. Check the PostgreSQL setup.")
            else:
                st.error(f"The demo patient request failed (HTTP {exc.response.status_code}).")


def render_new_demo_patient() -> None:
    with st.form("new_demo_patient"):
        name = st.text_input("Fictional name", max_chars=60)
        create = st.form_submit_button("Create profile")
    if create and name.strip():
        response = httpx2.post(
            f"{API_URL}/demo-patients", json={"display_name": name}, timeout=None
        )
        response.raise_for_status()
        use_demo_patient(response.json())
    elif create:
        st.error("Enter a fictional name.")


def render_existing_demo_patient() -> None:
    response = httpx2.get(f"{API_URL}/demo-patients", timeout=None)
    response.raise_for_status()
    profiles = response.json()
    if not profiles:
        st.write("No profiles yet. Use New profile to create one.")
        return

    with st.form("open_demo_patient"):
        selected = st.selectbox(
            "Saved profiles",
            profiles,
            index=None,
            format_func=lambda profile: f"{profile['display_name']} · {profile['patient_id'][:8]}",
            placeholder="Choose a profile (optional)",
        )
        code = st.text_input("Recovery code", type="password", max_chars=100)
        reopen = st.form_submit_button("Open profile")
    if not reopen:
        return
    if not (token := code.strip()):
        st.error("Enter your recovery code.")
        return

    response = httpx2.get(
        f"{API_URL}/demo-patients/me",
        headers={"X-Patient-Session": token},
        timeout=None,
    )
    if response.status_code in (401, 422):
        st.error("That recovery code is invalid.")
        return
    response.raise_for_status()
    profile = response.json()
    if selected is not None and profile["patient_id"] != selected["patient_id"]:
        st.error("That recovery code belongs to a different profile.")
        return
    use_demo_patient({**profile, "session_token": token})


# Streamlit reruns this whole script on every interaction; session_state survives reruns.
st.set_page_config(page_title="Big Smile Clinic", page_icon="🦷")
st.title("Big Smile Clinic assistant")

if "conversation_id" not in st.session_state:
    start_new_conversation()

with st.sidebar:
    st.button("New conversation", on_click=start_new_conversation)
    st.caption(f"Conversation id: `{st.session_state.conversation_id}`")
    render_demo_patient()

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

if text := st.chat_input("Type your message", max_chars=MAX_MESSAGE_CHARS):
    with st.chat_message("user"):
        st.markdown(text)
    try:
        with st.spinner("Thinking..."):
            reply = ask_backend(st.session_state.conversation_id, text)
    except httpx2.RequestError:
        st.error(f"Could not reach the API at {API_URL}. Is it running?")
    except httpx2.HTTPStatusError as exc:
        if exc.response.status_code == 409:
            st.error(
                "Open Google Calendar from the sidebar and connect in this tab to test booking."
            )
        else:
            st.error(
                f"The assistant could not answer (HTTP {exc.response.status_code}). Try again."
            )
    else:
        # Saved only on success, like the server: a failed question is not kept.
        st.session_state.messages += [
            {"role": "user", "content": text},
            {"role": "assistant", "content": reply},
        ]
        with st.chat_message("assistant"):
            st.markdown(reply)
