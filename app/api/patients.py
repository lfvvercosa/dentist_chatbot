"""Local endpoints for creating a fictional patient and viewing their bookings."""

import logging
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, HTTPException, Request, Response

from app.persistence.patients import PostgresPatientStore
from app.schemas.patient import (
    DemoAppointment,
    DemoPatientProfile,
    DemoPatientSession,
    NewDemoPatient,
)

router = APIRouter(prefix="/demo-patients")
logger = logging.getLogger(__name__)
PatientToken = Annotated[
    str | None, Header(alias="X-Patient-Session", pattern=r"^[A-Za-z0-9_-]{43}$")
]


def _patient_store(request: Request) -> PostgresPatientStore:
    if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403, "Demo patient profiles are available on localhost.")
    store = getattr(request.app.state, "demo_patients", None)
    if store is None:
        raise HTTPException(503, "Set CONVERSATION_DATABASE_URL to use demo patient profiles.")
    return store


def _authenticated_patient(request: Request, token: str | None) -> tuple[UUID, str]:
    if token is None:
        raise HTTPException(401, "A demo patient session is required.")
    try:
        patient = _patient_store(request).find_session(token)
    except psycopg.Error:
        raise HTTPException(503, "Demo patient storage is temporarily unavailable.") from None
    if patient is None:
        raise HTTPException(401, "The demo patient session is invalid.")
    return patient


def resolve_demo_patient(request: Request, token: str | None) -> UUID:
    patient_id, _ = _authenticated_patient(request, token)
    return patient_id


@router.post("", status_code=201)
def create_patient(
    profile: NewDemoPatient, request: Request, response: Response
) -> DemoPatientSession:
    response.headers["Cache-Control"] = "no-store"
    try:
        patient_id, token = _patient_store(request).create(profile.display_name)
    except psycopg.Error:
        raise HTTPException(503, "Demo patient storage is temporarily unavailable.") from None
    logger.info("demo_patient action=create outcome=ok")
    return DemoPatientSession(
        patient_id=patient_id, display_name=profile.display_name, session_token=token
    )


@router.get("")
def list_profiles(request: Request, response: Response) -> list[DemoPatientProfile]:
    response.headers["Cache-Control"] = "no-store"
    try:
        profiles = _patient_store(request).profiles()
    except psycopg.Error:
        raise HTTPException(503, "Demo patient storage is temporarily unavailable.") from None
    return [
        DemoPatientProfile(patient_id=patient_id, display_name=display_name)
        for patient_id, display_name in profiles
    ]


@router.get("/me")
def current_patient(
    request: Request, response: Response, patient_token: PatientToken = None
) -> DemoPatientProfile:
    response.headers["Cache-Control"] = "no-store"
    patient_id, display_name = _authenticated_patient(request, patient_token)
    return DemoPatientProfile(patient_id=patient_id, display_name=display_name)


@router.get("/appointments")
def patient_appointments(
    request: Request, response: Response, patient_token: PatientToken = None
) -> list[DemoAppointment]:
    response.headers["Cache-Control"] = "no-store"
    patient_id = resolve_demo_patient(request, patient_token)
    try:
        bookings = _patient_store(request).appointments(patient_id)
    except psycopg.Error:
        raise HTTPException(503, "Demo patient storage is temporarily unavailable.") from None
    return [
        DemoAppointment(
            reference=booking.reference,
            dentist_id=booking.proposal.slot.dentist_id,
            service_id=booking.proposal.slot.service_id,
            starts_at=booking.proposal.slot.interval.start,
            ends_at=booking.proposal.slot.interval.end,
            status=(
                "rescheduling_pending"
                if booking.pending_reschedule is not None
                else {
                    "none": "verified",
                    "unknown": "cancellation_pending",
                    "cancelled": "cancelled",
                }[booking.cancellation_status]
            ),
        )
        for booking in bookings
    ]
