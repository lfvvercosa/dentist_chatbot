"""Local Google authorization and availability preview via FastAPI."""

import os
import secrets
from collections import Counter
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import httpx2
import streamlit as st

API_URL = os.environ.get("CHAT_API_URL", "http://localhost:8000").rstrip("/")


def request(method: str, path: str, **kwargs) -> httpx2.Response:
    response = httpx2.request(
        method,
        f"{API_URL}/google-calendar/{path}",
        headers={"X-Calendar-Session": st.session_state.calendar_session},
        timeout=30,
        **kwargs,
    )
    response.raise_for_status()
    return response


def connect() -> None:
    if st.button("Connect Google Calendar"):
        st.session_state.calendar_authorize_url = request("POST", "oauth/start").json()["url"]
    if url := st.session_state.get("calendar_authorize_url"):
        st.link_button("Continue to Google", url)
        st.caption("Finish Google sign-in in the new tab, then refresh the connection here.")
        st.button("Refresh connection")


def show_availability(setup: dict, dentist_id: str) -> None:
    st.subheader("Check availability")
    st.caption(f"Times are in {setup['timezone']}.")
    services = {
        item["id"]: item["name"] for item in setup["services"] if dentist_id in item["dentist_ids"]
    }
    if not services:
        st.info("This dentist has no configured services.")
        return
    with st.form(f"preview_{dentist_id}"):
        service_id = st.selectbox("Service", list(services), format_func=services.__getitem__)
        today = date.fromisoformat(setup["today"])
        day = st.date_input(
            "Date", today, min_value=today, max_value=date.fromisoformat(setup["last_date"])
        )
        start = st.time_input("Start time", time(10), step=60)
        if not st.form_submit_button("Check availability"):
            return
    result = request(
        "POST",
        "preview",
        json={
            "dentist_id": dentist_id,
            "service_id": service_id,
            "day": day.isoformat(),
            "start": start.isoformat(),
        },
    ).json()

    def format_interval(interval: dict) -> str:
        zone = ZoneInfo(setup["timezone"])
        start = datetime.fromisoformat(interval["start"]).astimezone(zone)
        end = datetime.fromisoformat(interval["end"]).astimezone(zone)
        return f"{start:%H:%M}–{end:%H:%M}"

    if result["slots"]:
        available = format_interval(result["slots"][0]["interval"])
        st.success(f"{available} is available for {services[service_id]}.")
    else:
        st.warning("That appointment time is unavailable.")
    busy = ", ".join(format_interval(interval) for interval in result["busy"])
    st.write(f"Google busy times during clinic hours: {busy or 'none'}.")


def show_setup() -> None:
    setup = request("GET", "setup").json()
    booking_enabled = setup.get("booking_enabled", False)
    if booking_enabled:
        st.caption("Google test booking · Fictional appointments on configured test calendars")
    else:
        st.caption("Local test calendars · Read-only availability")
    if not setup["connected"]:
        if setup.get("saved_connection") and st.button("Restore saved Google connection"):
            request("POST", "oauth/restore")
            st.rerun()
        connect()
        return

    st.session_state.pop("calendar_authorize_url", None)
    st.success("Google Calendar connected.")
    if booking_enabled:
        st.caption("Open the chat in this tab to test booking.")
    if st.button("Disconnect"):
        request("DELETE", "connection")
        # Reset calendar widgets in case the next account has a different calendar list.
        st.session_state.calendar_session = secrets.token_urlsafe(32)
        if booking_enabled:
            st.session_state.pop("conversation_id", None)
            st.session_state.pop("messages", None)
        st.rerun()
    calendars = setup["calendars"]
    if not calendars:
        st.info("Create a secondary test calendar in Google Calendar, then reconnect.")
        return

    dentists = setup["dentists"]
    dentist_id = st.selectbox("Dentist", list(dentists), format_func=dentists.__getitem__)
    saved = setup["assignments"].get(dentist_id)
    if booking_enabled:
        st.caption(f"Assigned calendar: {calendars[saved]}")
        show_availability(setup, dentist_id)
        return

    choices = [None, *calendars]
    name_counts = Counter(calendars.values())

    def calendar_label(calendar_id: str | None) -> str:
        if calendar_id is None:
            return "No calendar"
        name = calendars[calendar_id]
        return f"{name} ({calendar_id})" if name_counts[name] > 1 else name

    calendar_id = st.selectbox(
        "Google Calendar",
        choices,
        index=choices.index(saved),
        format_func=calendar_label,
        key=f"calendar_assignment_{dentist_id}",
    )
    if st.button("Save assignment"):
        request("PUT", "assignment", json={"dentist_id": dentist_id, "calendar_id": calendar_id})
        saved = calendar_id
    if saved is not None:
        st.caption(f"Assigned calendar: {calendars[saved]}")
        show_availability(setup, dentist_id)


st.set_page_config(page_title="Google Calendar · Big Smile Clinic")
st.title("Google Calendar setup")
if "calendar_session" not in st.session_state:
    st.session_state.calendar_session = secrets.token_urlsafe(32)

try:
    show_setup()
except httpx2.RequestError:
    st.error(f"Could not reach the API at {API_URL}. Is it running?")
except httpx2.HTTPStatusError as exc:
    try:
        detail = exc.response.json().get("detail")
    except ValueError:
        detail = None
    st.error(detail if isinstance(detail, str) else "Google Calendar setup could not finish.")
