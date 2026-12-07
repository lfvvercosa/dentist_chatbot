"""Internal conversation state, separate from the public chat API schemas."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from app.core.clinic_config import Slug
from app.llm.client import ChatMessage
from app.schemas.appointment import (
    AppointmentSlot,
    BookingProposal,
    DatePreference,
    DentistPreference,
    TimePreference,
)
from app.schemas.booking import BookingOperation, CancellationProposal, RescheduleProposal

ConversationStage = Literal[
    "chatting",
    "collecting_preferences",
    "offering_slots",
    "awaiting_confirmation",
    "ready_to_book",
    "booked",
    "booking_unknown",
    "cancelled",
    "cancellation_unknown",
]


class ConversationState(BaseModel):
    """Message history and scheduling state for one conversation."""

    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage] = Field(default_factory=list)
    stage: ConversationStage = "chatting"
    service_id: Slug | None = None
    dentist_preference: DentistPreference = Field(default_factory=DentistPreference)
    date_preference: DatePreference | None = None
    time_preference: TimePreference | None = None
    candidate_slots: list[AppointmentSlot] = Field(default_factory=list)
    slots_checked_at: AwareDatetime | None = None
    selected_slot: AppointmentSlot | None = None
    booking_proposal: BookingProposal | None = None
    cancellation_proposal: CancellationProposal | None = None
    reschedule_proposal: RescheduleProposal | None = None
    # Calendar-side-effect bookkeeping survives draft corrections/withdrawal/escalation.
    booking_operation: BookingOperation | None = None
    completed_bookings: list[BookingOperation] = Field(default_factory=list)

    @field_validator("completed_bookings")
    @classmethod
    def require_verified_history(cls, values: list[BookingOperation]) -> list[BookingOperation]:
        if any(item.status != "verified" for item in values):
            raise ValueError("completed bookings must contain verified operations")
        return values

    def verified_booking(self, operation_id: UUID) -> BookingOperation | None:
        current = self.booking_operation
        if current is not None and current.operation_id == operation_id:
            return current if current.status == "verified" else None
        return next(
            (item for item in self.completed_bookings if item.operation_id == operation_id), None
        )
