"""Application entry point: interpret a message, run the workflow, then save the accepted turn."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from re import fullmatch
from threading import Lock
from typing import Annotated, Literal, TypedDict
from uuid import UUID, uuid4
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
from app.persistence.conversations import ConversationStorageError, PostgresConversationStore
from app.prompts.system_prompt import CalendarMode, build_turn_prompt
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingService
from app.services.booking.turn import BookingTurnService
from app.services.calendars.calendar import CalendarError
from app.services.escalation import EscalationService
from app.services.scheduling.availability import AvailabilityService
from app.services.scheduling.confirmation import clear_booking
from app.services.scheduling.workflow import SchedulingWorkflow, TurnOutcome

logger = logging.getLogger(__name__)


class _TurnState(TypedDict, total=False):
    language: ResponseLanguage
    now: Annotated[datetime, UntrackedValue]
    result: Annotated[LLMResult, UntrackedValue]
    outcome: Annotated[TurnOutcome, UntrackedValue]
    reply: Annotated[str, UntrackedValue]


@dataclass
class _TurnLog:
    """Request-local observations. The log serializes an explicit set of fields."""

    request_id: str = field(default_factory=lambda: uuid4().hex)
    start: float = field(default_factory=time.perf_counter)
    nodes: list[str] = field(default_factory=list)
    result: LLMResult | None = None
    accepted: TurnOutcome | None = None
    booking_action: str = "none"
    booking_outcome: str = "not_attempted"
    error_reason: str | None = None
    provider_status: int | None = None
    fallback: bool = False


@dataclass(frozen=True)
class _TurnContext:
    state: ConversationState
    user_message: ChatMessage
    save_state: Callable[[], None] | None
    patient_id: UUID | None
    log: _TurnLog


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
        self._escalation = escalation
        self._workflow = SchedulingWorkflow(
            clinic,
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
                patient_appointments=store.patient_appointments if store else None,
            )
            if booking is not None
            else None
        )
        graph = StateGraph(_TurnState, context_schema=_TurnContext)
        graph.add_node("interpret_and_triage", self._interpret_and_triage)
        graph.add_node("handle_scheduling", self._handle_scheduling)
        graph.add_node("record_reply", self._record_reply)
        graph.add_edge(START, "interpret_and_triage")
        graph.add_edge("record_reply", END)
        self._graph = graph.compile(
            checkpointer=checkpointer if checkpointer is not None else InMemorySaver()
        )

    def handle_message(
        self, conversation_id: str, message: str, *, patient_id: UUID | None = None
    ) -> str:
        log = _TurnLog()
        try:
            if self._store is not None:
                with self._store.turn(conversation_id, patient_id=patient_id) as (
                    state,
                    save_state,
                ):
                    return self._process_turn(
                        conversation_id, message, state, log, save_state, patient_id
                    )
            # Hold the registry guard only while obtaining a shared lock, never during a turn.
            with self._lock_registry_guard:
                guard = self._turn_locks.setdefault(conversation_id, Lock())
            with guard:
                state = self._states.setdefault(conversation_id, ConversationState())
                return self._process_turn(conversation_id, message, state, log)
        except ConversationStorageError:
            log.error_reason = "conversation_storage"
            log.fallback = False
            raise
        except CalendarError:
            log.error_reason = "calendar_error"
            raise
        except LLMError as exc:
            log.error_reason = log.error_reason or exc.reason
            log.provider_status = exc.provider_status
            raise
        except Exception:
            log.error_reason = "unexpected_error"
            raise
        finally:
            _log_turn(
                log,
                conversation_id,
                self._calendar_mode,
                "postgres" if self._store is not None else "memory",
            )

    def _process_turn(
        self,
        conversation_id: str,
        message: str,
        state: ConversationState,
        log: _TurnLog,
        save_state: Callable[[], None] | None = None,
        patient_id: UUID | None = None,
    ) -> str:
        if self._booking is not None and self._store is None:
            self._booking.sync_cancellations(state)
        turn = _TurnContext(state, ChatMessage("user", message), save_state, patient_id, log)
        # Chat data stays local even when LangSmith tracing is enabled in the environment.
        with tracing_context(enabled=False):
            output = self._graph.invoke(
                {},
                {"configurable": {"thread_id": conversation_id}},
                context=turn,
                durability="exit",
            )
        return output["reply"]

    def _interpret_and_triage(
        self, graph_state: _TurnState, runtime: Runtime[_TurnContext]
    ) -> Command[Literal["handle_scheduling", "record_reply", "__end__"]]:
        turn = runtime.context
        state = turn.state
        turn.log.nodes.append("interpret_and_triage")
        try:
            now = self._current_time()
            prompt = build_turn_prompt(
                self._system_prompt,
                state,
                now=now,
                booking_enabled=self._booking_turn is not None,
                calendar_mode=self._calendar_mode,
                rescheduling_enabled=(
                    turn.patient_id is not None
                    and self._store is not None
                    and self._booking_turn is not None
                ),
            )
            result = self._llm.generate(prompt, [*state.messages, turn.user_message])
        except LLMError as exc:
            return self._interpretation_failed(turn, graph_state, exc, reason=exc.reason)

        turn.log.result = result
        escalation_reply = self._escalation.reply(result.escalation, result.language)
        if escalation_reply is not None:
            outcome = TurnOutcome(next_state=clear_booking(state), reply=escalation_reply)
            return Command(update={"result": result, "outcome": outcome}, goto="record_reply")
        return Command(update={"result": result, "now": now}, goto="handle_scheduling")

    def _handle_scheduling(
        self, graph_state: _TurnState, runtime: Runtime[_TurnContext]
    ) -> Command[Literal["record_reply", "__end__"]]:
        turn = runtime.context
        state = turn.state
        result = graph_state["result"]
        turn.log.nodes.append("handle_scheduling")
        try:
            outcome = self._workflow.process(state, result, graph_state["now"])
        except LLMError as exc:
            return self._interpretation_failed(turn, graph_state, exc, reason="invalid_proposal")

        turn.log.booking_action = outcome.booking_action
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
        if self._booking_turn is not None and outcome.booking_action != "none":
            # Guarded actions use the accepted draft and register operations on canonical state.
            _apply_state(state, outcome.next_state)
            outcome = self._booking_turn.complete(
                state,
                result,
                outcome,
                save_before_write=turn.save_state,
                patient_id=turn.patient_id,
            )
        turn.log.booking_outcome = outcome.booking_outcome
        return Command(update={"outcome": outcome}, goto="record_reply")

    def _record_reply(self, graph_state: _TurnState, runtime: Runtime[_TurnContext]) -> _TurnState:
        turn = runtime.context
        state = turn.state
        turn.log.nodes.append("record_reply")
        result, outcome = graph_state["result"], graph_state["outcome"]
        _apply_state(state, outcome.next_state)
        outcome = replace(outcome, next_state=state)
        # Save only the actual successful reply; workflows never edit message history.
        state.messages.extend([turn.user_message, ChatMessage("assistant", outcome.reply)])
        if turn.save_state is not None:
            turn.save_state()
        turn.log.accepted = outcome
        return {"reply": outcome.reply, "language": result.language}

    def _interpretation_failed(
        self, turn: _TurnContext, graph_state: _TurnState, error: LLMError, *, reason: str
    ) -> Command[Literal["__end__"]]:
        turn.log.error_reason = reason
        turn.log.provider_status = error.provider_status
        if self._booking_turn is not None:
            fallback = self._booking_turn.interpretation_failure_reply(
                turn.state, graph_state.get("language", "pt")
            )
            if fallback is not None:
                turn.log.fallback = True
                return Command(update={"reply": fallback}, goto=END)
        raise error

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
    state.reschedule_proposal = proposed.reschedule_proposal


def _log_turn(
    log: _TurnLog, conversation_id: str, calendar_mode: CalendarMode, storage: str
) -> None:
    status = "ok" if log.accepted is not None and log.error_reason is None else "error"
    if log.fallback:
        status = "fallback"
    fields = {
        "request_id": log.request_id,
        "conversation_ref": sha256(conversation_id.encode(errors="surrogatepass")).hexdigest()[:16],
        "outcome": status,
        "latency_ms": round((time.perf_counter() - log.start) * 1000),
        "nodes": ",".join(log.nodes) or "none",
        "calendar_mode": calendar_mode,
        "storage": storage,
    }
    if (result := log.result) is not None:
        fields.update(
            model=result.model
            if fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", result.model)
            else "unknown",
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            language=result.language,
            escalation=result.escalation,
            intent=result.intent,
        )
    if (outcome := log.accepted) is not None:
        preferences = outcome.preference_status
        fields.update(
            stage=outcome.next_state.stage,
            preferences_complete=preferences.is_complete if preferences is not None else None,
            missing_preferences=(",".join(preferences.missing) or "none") if preferences else None,
            preference_conflicts=(",".join(preferences.conflicts) or "none")
            if preferences
            else None,
            availability=outcome.availability_outcome,
            offered_slots=outcome.offered_slots,
        )
    fields.update(booking_action=log.booking_action, booking_outcome=log.booking_outcome)
    if result is not None:
        if result.cancellation_update is not None:
            fields["cancellation_action"] = result.cancellation_update.action
        if result.reschedule_update is not None:
            fields["reschedule_action"] = result.reschedule_update.action
    if log.error_reason is not None:
        fields["reason"] = log.error_reason
    if log.provider_status is not None:
        fields["provider_status"] = log.provider_status
    logger.log(
        logging.INFO if status == "ok" else logging.WARNING,
        "chat %s",
        " ".join(f"{key}={value}" for key, value in fields.items()),
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)
