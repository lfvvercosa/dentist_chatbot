"""Validated LLM output, separate from the public HTTP response contract."""

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.llm.client import ConversationIntent, EscalationLevel, ResponseLanguage
from app.schemas.appointment import (
    BookingRequestUpdate,
    ConfirmationUpdate,
    DatePreferenceUpdate,
    DentistPreferenceUpdate,
    ServicePreferenceUpdate,
    SlotSelectionUpdate,
    TimePreferenceUpdate,
)
from app.schemas.booking import CancellationUpdate, RescheduleUpdate


class AssistantDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    escalation: EscalationLevel = Field(description="Escalation needed in the current context")
    language: ResponseLanguage = Field(description="Patient's language; Portuguese if unclear")
    intent: ConversationIntent = Field(
        description="booking for a new appointment request or its follow-up; other otherwise"
    )
    service_update: ServicePreferenceUpdate = Field(
        description="Change to the requested service in the current patient message"
    )
    dentist_update: DentistPreferenceUpdate = Field(
        description="Change to the dentist preference in the current patient message"
    )
    date_update: DatePreferenceUpdate = Field(
        description="Change to the date preference in the current patient message"
    )
    time_update: TimePreferenceUpdate = Field(
        description="Change to the time preference in the current patient message"
    )
    slot_update: SlotSelectionUpdate = Field(
        description="Choice from saved candidate slots; keep or clarify with clear otherwise"
    )
    confirmation_update: ConfirmationUpdate = Field(
        description="Response to the exact saved booking proposal, or abandonment of the draft"
    )
    booking_request_update: BookingRequestUpdate = Field(
        description="Separate appointment after the current verified booking; keep otherwise"
    )
    cancellation_update: CancellationUpdate | None = Field(
        default=None, description="Cancellation request or response to a saved cancellation summary"
    )
    reschedule_update: RescheduleUpdate | None = Field(
        default=None, description="Request, status check, or response to a saved reschedule summary"
    )
    booking_lookup: bool = Field(
        default=False, description="Explicit request to list existing demo bookings"
    )
    booking_answer: str | None = Field(
        description="Clinic answer alongside a booking follow-up; no questions; null otherwise"
    )
    reply: str = Field(description="Normal reply for none; empty string when escalating")

    @model_validator(mode="after")
    def require_normal_reply(self) -> "AssistantDecision":
        if self.escalation == "none" and not self.reply:
            raise ValueError("a normal reply must not be empty")
        return self
