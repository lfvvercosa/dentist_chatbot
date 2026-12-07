"""Backend-owned calendar operation records, separate from conversational approval."""

from datetime import date, time
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.appointment import AppointmentSlot, BookingProposal


class CancellationUpdate(BaseModel):
    """A request targets a booking; a response targets the saved cancellation summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["request", "confirm", "decline"]
    reference_id: UUID | None = Field(
        description="Current booking operation ID for request, or exact cancellation proposal ID "
        "for confirm/decline. Null only when no matching booking can be identified for request."
    )
    booking_reference: str | None = Field(
        default=None,
        pattern=r"^[Dd][Ee][Mm][Oo]-[0-9A-Fa-f]{12}$",
        description="Public DEMO reference explicitly supplied for a cancellation request",
    )

    @model_validator(mode="after")
    def require_confirmation_reference(self) -> "CancellationUpdate":
        if self.action != "request" and self.reference_id is None:
            raise ValueError("a cancellation response requires the saved proposal ID")
        if self.booking_reference is not None and (
            self.action != "request" or self.reference_id is not None
        ):
            raise ValueError("use the public reference instead of an operation ID for a request")
        return self


class CancellationProposal(BaseModel):
    """One cancellation summary revision for a specific verified booking."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: UUID
    booking_proposal_id: UUID | None = None
    proposal_id: UUID = Field(default_factory=uuid4)


class RescheduleUpdate(BaseModel):
    """Interpreted request, status check, or response to a saved move summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["request", "confirm", "decline", "status"]
    booking_reference: str | None = Field(
        default=None, pattern=r"^[Dd][Ee][Mm][Oo]-[0-9A-Fa-f]{12}$"
    )
    proposal_id: UUID | None = None
    day: date | None = None
    start: time | None = None

    @model_validator(mode="after")
    def validate_action(self) -> "RescheduleUpdate":
        if self.action in ("confirm", "decline"):
            if self.proposal_id is None or any(
                value is not None for value in (self.booking_reference, self.day, self.start)
            ):
                raise ValueError("a reschedule response requires only the saved proposal ID")
        elif self.proposal_id is not None or (
            self.action == "status" and (self.day is not None or self.start is not None)
        ):
            raise ValueError("invalid reschedule request or status fields")
        if self.start is not None and self.start.tzinfo is not None:
            raise ValueError("the requested start must be in local clinic time")
        return self


class RescheduleProposal(BaseModel):
    """Exact replacement slot bound to the current version of a verified appointment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: UUID
    previous_proposal_id: UUID
    target: AppointmentSlot
    proposal_id: UUID = Field(default_factory=uuid4)


class BookingOperation(BaseModel):
    """One operation bound to an exact proposal; callers retain it before any write.

    A creation response can supply an event ID while status remains in_progress. Only
    matching read-back permits verified. failed records a definite first-attempt failure
    (including rejection before submission); it must not replace an earlier unknown result
    merely because a later retry was rejected.
    This record validates data shape; workflow authorization/transitions remain code rules.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: UUID = Field(default_factory=uuid4)
    proposal: BookingProposal
    status: Literal["in_progress", "verified", "failed", "unknown"] = "in_progress"
    event_id: str | None = Field(default=None, strict=True, min_length=1)
    cancellation_status: Literal["none", "unknown", "cancelled"] = "none"
    pending_reschedule: RescheduleProposal | None = None

    @model_validator(mode="after")
    def require_verified_event_id(self) -> "BookingOperation":
        if self.status == "verified" and self.event_id is None:
            raise ValueError("a verified operation requires an event_id")
        if self.cancellation_status != "none" and self.status != "verified":
            raise ValueError("cancellation requires a verified booking")
        if (pending := self.pending_reschedule) is not None and (
            self.status != "verified"
            or self.cancellation_status != "none"
            or pending.operation_id != self.operation_id
            or pending.previous_proposal_id != self.proposal.proposal_id
            or pending.target.dentist_id != self.proposal.slot.dentist_id
            or pending.target.service_id != self.proposal.slot.service_id
            or pending.target.interval.overlaps(self.proposal.slot.interval)
        ):
            raise ValueError("a pending move must match the active appointment and revision")
        return self

    @property
    def reference(self) -> str:
        """Stable demo reference rendered by Python, never an LLM-invented provider ID."""
        return f"DEMO-{self.operation_id.hex[:12].upper()}"
