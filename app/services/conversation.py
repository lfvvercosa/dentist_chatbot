"""Application entry point: interpret a message, run the workflow, then save the accepted turn."""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from threading import Lock
from typing import Annotated, Literal, TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo

from langgraph.channels import UntrackedValue
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command
from langsmith import tracing_context

from app.core.clinic_config import ClinicConfig
from app.llm.client import ChatMessage, LLMClient, LLMError, LLMResult, ResponseLanguage
from app.persistence.conversations import PostgresConversationStore
from app.prompts.system_prompt import CalendarMode, build_turn_prompt
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingService
from app.services.booking.turn import BookingTurnService
from app.services.escalation import EscalationService
from app.services.scheduling.availability import AvailabilityService
from app.services.scheduling.workflow import SchedulingWorkflow, TurnOutcome

logger = logging.getLogger(__name__)


class _TurnState(TypedDict, total=False):
    language: ResponseLanguage
    result: Annotated[LLMResult, UntrackedValue]
    outcome: Annotated[TurnOutcome, UntrackedValue]
    reply: Annotated[str, UntrackedValue]


@dataclass(frozen=True)
class _TurnContext:
    conversation_id: str
    request_id: str
    state: ConversationState
    user_message: ChatMessage
    start: float
    save_state: Callable[[], None] | None
    patient_id: UUID | None


class ConversationService:
    """Loads or retains conversation state and serializes complete turns per conversation.

    In-memory locks and state belong to this service instance. The PostgreSQL store locks
    and writes the state in the database instead.
    """

    def __init__(
        self,
        llm: LLMClient,
        system_prompt: str,
        escalation: EscalationService,
        clinic: ClinicConfig,
        *,
        availability: AvailabilityService,
        clock: Callable[[], datetime] | None = None,
        booking: BookingService | None = None,
        calendar_mode: CalendarMode = "mock",
        store: PostgresConversationStore | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
    ):
        self._llm = llm
        self._system_prompt = system_prompt
        self._calendar_mode = calendar_mode
        self._workflow = SchedulingWorkflow(
            clinic,
            escalation,
            availability,
            lookup_enabled=calendar_mode == "google_test" and booking is not None,
        )
        self._timezone = ZoneInfo(clinic.timezone)
        self._clock = clock or _utc_now
        self._store = store
        self._states: dict[str, ConversationState] = {}
        self._turn_locks = {}
        self._lock_registry_guard = Lock()
        self._booking = booking
        self._booking_turn = (
            BookingTurnService(
                booking,
                self._workflow,
                clinic,
                self._current_time,
                visible_calendar_operations=store.visible_calendar_operations if store else None,
            )
            if booking is not None
            else None
        )
        graph = StateGraph(_TurnState, context_schema=_TurnContext)
        graph.add_node("plan_turn", self._plan_turn)
        graph.add_node("complete_turn", self._complete_turn)
        graph.add_edge(START, "plan_turn")
        graph.add_edge("complete_turn", END)
        self._graph = graph.compile(
            checkpointer=checkpointer if checkpointer is not None else InMemorySaver()
        )

    def handle_message(
        self, conversation_id: str, message: str, *, patient_id: UUID | None = None
    ) -> str:
        if self._store is not None:
            with self._store.turn(conversation_id, patient_id=patient_id) as (state, save_state):
                return self._process_turn(conversation_id, message, state, save_state, patient_id)
        # Hold the registry guard only while obtaining a shared lock, never during a turn.
        with self._lock_registry_guard:
            guard = self._turn_locks.setdefault(conversation_id, Lock())
        with guard:
            state = self._states.setdefault(conversation_id, ConversationState())
            return self._process_turn(conversation_id, message, state)

    def _process_turn(
        self,
        conversation_id: str,
        message: str,
        state: ConversationState,
        save_state: Callable[[], None] | None = None,
        patient_id: UUID | None = None,
    ) -> str:
        if self._booking is not None and self._store is None:
            self._booking.sync_cancellations(state)
        turn = _TurnContext(
            conversation_id,
            uuid.uuid4().hex,
            state,
            ChatMessage("user", message),
            time.perf_counter(),
            save_state,
            patient_id,
        )
        # Chat data stays local even when LangSmith tracing is enabled in the environment.
        with tracing_context(enabled=False):
            output = self._graph.invoke(
                {},
                {"configurable": {"thread_id": conversation_id}},
                context=turn,
                durability="exit",
            )
        return output["reply"]

    def _plan_turn(
        self, graph_state: _TurnState, runtime: Runtime[_TurnContext]
    ) -> Command[Literal["complete_turn", "__end__"]]:
        turn = runtime.context
        state = turn.state
        try:
            now = self._current_time()
            prompt = build_turn_prompt(
                self._system_prompt,
                state,
                now=now,
                booking_enabled=self._booking_turn is not None,
                calendar_mode=self._calendar_mode,
            )
            result = self._llm.generate(prompt, [*state.messages, turn.user_message])
            outcome = self._workflow.process(state, result, now)
        except LLMError as exc:
            logger.warning(
                "chat request_id=%s conversation_id=%s outcome=error latency_ms=%d error=%r",
                turn.request_id,
                turn.conversation_id,
                _elapsed_ms(turn.start),
                str(exc),
            )
            if self._booking_turn is not None:
                fallback = self._booking_turn.interpretation_failure_reply(
                    state, graph_state.get("language", "pt")
                )
                if fallback is not None:
                    return Command(update={"reply": fallback}, goto=END)
            raise
        return Command(update={"result": result, "outcome": outcome}, goto="complete_turn")

    def _complete_turn(self, graph_state: _TurnState, runtime: Runtime[_TurnContext]) -> _TurnState:
        turn = runtime.context
        state = turn.state
        result, outcome = graph_state["result"], graph_state["outcome"]
        if outcome.start_new_booking:
            operation = state.booking_operation
            # Workflow already validated a reference to this exact verified operation.
            if operation is None or operation.status != "verified":
                raise ValueError("a new booking requires a verified prior operation")
            if all(
                item.operation_id != operation.operation_id for item in state.completed_bookings
            ):
                state.completed_bookings = [*state.completed_bookings, operation]
            state.booking_operation = None
        _apply_state(state, outcome.next_state)
        if self._booking_turn is not None:
            outcome = self._booking_turn.complete(
                state,
                result,
                outcome,
                save_before_write=turn.save_state,
                patient_id=turn.patient_id,
            )
            _apply_state(state, outcome.next_state)
        outcome = replace(outcome, next_state=state)
        # Save only the actual successful reply; workflows never edit message history.
        state.messages.extend([turn.user_message, ChatMessage("assistant", outcome.reply)])
        if turn.save_state is not None:
            turn.save_state()
        _log_success(turn.request_id, turn.conversation_id, result, outcome, turn.start)
        return {"reply": outcome.reply, "language": result.language}

    def _current_time(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("the conversation clock must return a timezone-aware datetime")
        return now.astimezone(self._timezone)


def _apply_state(state: ConversationState, proposed: ConversationState) -> None:
    """Commit draft fields/history identity; calendar-operation bookkeeping is independent.

    BookingService binds operations directly to accepted state before I/O. A detached draft
    must never restore an older operation snapshot or erase a write attempt on successful apply.
    """
    if state is proposed:
        return
    state.stage = proposed.stage
    state.service_id = proposed.service_id
    state.dentist_preference = proposed.dentist_preference
    state.date_preference = proposed.date_preference
    state.time_preference = proposed.time_preference
    state.candidate_slots = proposed.candidate_slots
    state.slots_checked_at = proposed.slots_checked_at
    state.selected_slot = proposed.selected_slot
    state.booking_proposal = proposed.booking_proposal
    state.cancellation_proposal = proposed.cancellation_proposal


def _log_success(
    request_id: str, conversation_id: str, result: LLMResult, outcome: TurnOutcome, start: float
) -> None:
    # Fixed metadata only: patient text, clinic names, and provider details stay out of logs.
    status = outcome.preference_status
    logger.info(
        "chat request_id=%s conversation_id=%s outcome=ok latency_ms=%d model=%s "
        "input_tokens=%d output_tokens=%d escalation=%s intent=%s stage=%s "
        "preferences_complete=%s missing_preferences=%s preference_conflicts=%s "
        "availability=%s offered_slots=%d booking_outcome=%s",
        request_id,
        conversation_id,
        _elapsed_ms(start),
        result.model,
        result.input_tokens,
        result.output_tokens,
        result.escalation,
        result.intent,
        outcome.next_state.stage,
        status.is_complete if status is not None else None,
        (",".join(status.missing) or "none") if status is not None else None,
        (",".join(status.conflicts) or "none") if status is not None else None,
        outcome.availability_outcome,
        outcome.offered_slots,
        outcome.booking_outcome,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _elapsed_ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)
