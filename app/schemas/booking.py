"""Backend-owned calendar operation records, separate from conversational approval."""

from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.appointment import BookingProposal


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

    @model_validator(mode="after")
    def require_verified_event_id(self) -> "BookingOperation":
        if self.status == "verified" and self.event_id is None:
            raise ValueError("a verified operation requires an event_id")
        return self

    @property
    def reference(self) -> str:
        """Stable demo reference rendered by Python, never an LLM-invented provider ID."""
        return f"DEMO-{self.operation_id.hex[:12].upper()}"
