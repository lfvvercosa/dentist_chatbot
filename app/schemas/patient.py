"""Public models for the local demo patient flow."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, StringConstraints


class NewDemoPatient(BaseModel):
    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
    ]


class DemoPatientProfile(BaseModel):
    patient_id: UUID
    display_name: str


class DemoPatientSession(DemoPatientProfile):
    session_token: str


class DemoAppointment(BaseModel):
    reference: str
    dentist_id: str
    service_id: str
    starts_at: datetime
    ends_at: datetime
    status: Literal["verified", "rescheduling_pending", "cancellation_pending", "cancelled"]
