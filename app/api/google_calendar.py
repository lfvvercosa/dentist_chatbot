"""Local developer endpoints for Google Calendar authorization and setup."""

from datetime import date, time
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.core.clinic_config import Slug
from app.services.calendars.calendar import CalendarError
from app.services.calendars.google_setup import CalendarSetupError, GoogleCalendarSetup
from app.services.scheduling.availability import SlotSearchError

router = APIRouter(prefix="/google-calendar")
SessionId = Annotated[str, Header(alias="X-Calendar-Session", pattern=r"^[\w-]{43}$")]


def require_local_google_calendar(request: Request) -> None:
    if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403, "Google Calendar setup is available on localhost.")


def get_google_calendars(request: Request) -> GoogleCalendarSetup:
    require_local_google_calendar(request)
    service = getattr(request.app.state, "google_calendar_setup", None)
    if service is None:
        raise HTTPException(503, "Set the Google Calendar OAuth client ID and secret in .env.")
    return service


Setup = Annotated[GoogleCalendarSetup, Depends(get_google_calendars)]


class AssignmentRequest(BaseModel):
    dentist_id: Slug
    calendar_id: str | None = Field(min_length=1)


class PreviewRequest(BaseModel):
    dentist_id: Slug
    service_id: Slug
    day: date
    start: time


@router.get("/setup")
def setup(service: Setup, session_id: SessionId) -> dict:
    try:
        return service.details(session_id)
    except CalendarError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/oauth/start")
def start_oauth(service: Setup, session_id: SessionId) -> dict[str, str]:
    return {"url": service.start(session_id)}


@router.post("/oauth/restore", status_code=204)
def restore(service: Setup, session_id: SessionId) -> None:
    try:
        service.restore(session_id)
    except CalendarSetupError as exc:
        raise HTTPException(400, str(exc)) from exc
    except CalendarError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/oauth/callback", response_class=PlainTextResponse)
def oauth_callback(service: Setup, state: str = "", code: str | None = None) -> PlainTextResponse:
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    try:
        service.finish(state, code)
    except CalendarSetupError as exc:
        return PlainTextResponse(str(exc), status_code=400, headers=headers)
    except CalendarError as exc:
        return PlainTextResponse(str(exc), status_code=502, headers=headers)
    return PlainTextResponse(
        "Google Calendar connected. Return to Streamlit and click Refresh connection.",
        headers=headers,
    )


@router.delete("/connection", status_code=204)
def disconnect(service: Setup, session_id: SessionId) -> None:
    try:
        service.disconnect(session_id)
    except CalendarError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.put("/assignment", status_code=204)
def assign(request: AssignmentRequest, service: Setup, session_id: SessionId) -> None:
    try:
        service.assign(session_id, request.dentist_id, request.calendar_id)
    except CalendarSetupError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/preview")
def preview(request: PreviewRequest, service: Setup, session_id: SessionId) -> dict:
    try:
        return service.preview(
            session_id, request.dentist_id, request.service_id, request.day, request.start
        )
    except (CalendarSetupError, SlotSearchError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except CalendarError as exc:
        raise HTTPException(502, str(exc)) from exc
