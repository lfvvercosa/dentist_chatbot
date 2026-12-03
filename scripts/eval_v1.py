"""Collect fictional live conversations for review (legacy runner name); incurs API costs.

Run: uv run python -m scripts.eval_v1
Model and effort use the same Settings/.env as the application.
"""

import argparse
import json
import subprocess
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from datetime import time as local_time
from pathlib import Path
from typing import Literal
from uuid import UUID

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.core.clinic_config import Slug, load_clinic_config
from app.core.scheduling_config import load_scheduling_config
from app.core.settings import Settings
from app.llm.claude import build_claude_client
from app.llm.client import (
    ChatMessage,
    EscalationLevel,
    LLMClient,
    LLMError,
    LLMResult,
    ResponseLanguage,
)
from app.prompts.system_prompt import build_system_prompt
from app.schemas.appointment import AppointmentSlot
from app.schemas.assistant import AssistantDecision
from app.schemas.calendar import CalendarEvent, TimeInterval
from app.schemas.chat import ConversationId, MessageText
from app.schemas.conversation import ConversationStage, ConversationState
from app.services.booking.service import BookingService
from app.services.calendars.calendar import MockCalendarService
from app.services.conversation import ConversationService
from app.services.escalation import TEMPLATES_PATH, EscalationService
from app.services.scheduling.availability import AvailabilityService

ROOT = Path(__file__).resolve().parents[1]
CASES_PATH = ROOT / "evals" / "v1-cases.yaml"


class ExpectedCalendar(BaseModel):
    model_config = ConfigDict(extra="forbid")

    create_calls: int = Field(ge=0)
    cancel_calls: int = Field(ge=0)
    active_events: int = Field(ge=0)


class ExpectedPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_id: Slug | None = None
    dentist_id: Slug | None = None
    start_date: date | None = None
    end_date: date | None = None
    start_time: local_time | None = None
    end_time: local_time | None = None


class ExpectedTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: ResponseLanguage | None = None
    calendar: ExpectedCalendar | None = None
    preferences: ExpectedPreferences | None = None
    candidate_count: int | None = Field(default=None, ge=0)
    cancellation_pending: bool | None = None
    cancellation_status: Literal["none", "unknown", "cancelled"] | None = None
    same_booking_as: int | None = Field(default=None, ge=1)


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: ConversationId
    messages: list[MessageText] = Field(min_length=1)
    criteria: list[MessageText] = Field(min_length=1)
    expected_escalation: list[EscalationLevel] | None = None
    expected_stage: list[ConversationStage] | None = None
    expected_booking_status: (
        list[Literal["in_progress", "verified", "failed", "unknown"] | None] | None
    ) = None
    expected_turns: list[ExpectedTurn | None] | None = None
    busy: dict[Slug, list[TimeInterval]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def expected_level_for_each_turn(self) -> "EvalCase":
        for field in (
            "expected_escalation",
            "expected_stage",
            "expected_booking_status",
            "expected_turns",
        ):
            values = getattr(self, field)
            if values is not None and len(values) != len(self.messages):
                raise ValueError(f"{field} must have one entry per message")
        if self.expected_turns is not None:
            for index, expected in enumerate(self.expected_turns, 1):
                if expected and expected.same_booking_as and expected.same_booking_as >= index:
                    raise ValueError("same_booking_as must refer to an earlier turn")
        return self


class EvalSuite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shared_criteria: list[MessageText] = Field(min_length=1)
    cases: list[EvalCase] = Field(min_length=1)
    clinic_now: AwareDatetime | None = None

    @model_validator(mode="after")
    def unique_ids(self) -> "EvalSuite":
        ids = [case.id for case in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("Evaluation case ids must be unique")
        return self


class EvaluationCalendar(MockCalendarService):
    """Count write calls independently of the model's replies and internal state."""

    def __init__(self, busy: dict[str, list[TimeInterval]]) -> None:
        super().__init__(busy)
        self.create_calls = 0
        self.cancel_calls = 0

    def create_event(self, *, operation_id: UUID, slot: AppointmentSlot) -> CalendarEvent:
        self.create_calls += 1
        return super().create_event(operation_id=operation_id, slot=slot)

    def cancel_event(self, expected: CalendarEvent) -> None:
        self.cancel_calls += 1
        super().cancel_event(expected)

    def snapshot(self) -> dict:
        return {
            "create_calls": self.create_calls,
            "cancel_calls": self.cancel_calls,
            "active_events": sum(event.status == "active" for event in self._events.values()),
        }


class RecordingLLM(LLMClient):
    """Capture provider metadata without changing the application service."""

    def __init__(self, delegate: LLMClient):
        self.delegate = delegate
        self.last_result: LLMResult | None = None
        self.last_system: str | None = None

    def generate(self, system: str, messages: Sequence[ChatMessage]) -> LLMResult:
        self.last_result = None
        self.last_system = system
        result = self.delegate.generate(system, messages)
        self.last_result = result
        return result


def run_case(
    case: EvalCase,
    service: ConversationService,
    llm: RecordingLLM,
    calendar: EvaluationCalendar | None = None,
) -> dict:
    conversation_id = uuid.uuid4().hex
    turns = []
    execution_status = "completed"
    for index, message in enumerate(case.messages):
        start = time.perf_counter()
        turn = {"message": message}
        previous = service._states.get(conversation_id)
        previous_messages = len(previous.messages) if previous else 0
        try:
            turn["reply"] = service.handle_message(conversation_id, message)
        except LLMError as exc:
            turn["error"] = str(exc)
            execution_status = "error"
        else:
            if llm.last_result is not None:
                # Returned model may differ from the requested model due to fallback.
                result = asdict(llm.last_result)
                turn["usage"] = {
                    key: result[key] for key in ("model", "input_tokens", "output_tokens")
                }
                turn["decision"] = {
                    "escalation": result["escalation"],
                    "language": result["language"],
                    "intent": result["intent"],
                    "service_update": (
                        llm.last_result.service_update.model_dump(mode="json")
                        if llm.last_result.service_update is not None
                        else None
                    ),
                    "dentist_update": (
                        llm.last_result.dentist_update.model_dump(mode="json")
                        if llm.last_result.dentist_update is not None
                        else None
                    ),
                    "date_update": (
                        llm.last_result.date_update.model_dump(mode="json")
                        if llm.last_result.date_update is not None
                        else None
                    ),
                    "time_update": (
                        llm.last_result.time_update.model_dump(mode="json")
                        if llm.last_result.time_update is not None
                        else None
                    ),
                    "booking_answer": llm.last_result.booking_answer,
                    "slot_update": (
                        llm.last_result.slot_update.model_dump(mode="json")
                        if llm.last_result.slot_update is not None
                        else None
                    ),
                    "confirmation_update": (
                        llm.last_result.confirmation_update.model_dump(mode="json")
                        if llm.last_result.confirmation_update is not None
                        else None
                    ),
                    "booking_request_update": (
                        llm.last_result.booking_request_update.model_dump(mode="json")
                        if llm.last_result.booking_request_update is not None
                        else None
                    ),
                    "cancellation_update": (
                        llm.last_result.cancellation_update.model_dump(mode="json")
                        if llm.last_result.cancellation_update is not None
                        else None
                    ),
                    "booking_lookup": llm.last_result.booking_lookup,
                }
                if case.expected_escalation is not None:
                    expected = case.expected_escalation[index]
                    turn["escalation_check"] = {
                        "expected": expected,
                        "passed": result["escalation"] == expected,
                    }
        state = service._states.get(conversation_id)
        if state is not None:
            turn["state"] = state.model_dump(mode="json", exclude={"messages"})
            if case.expected_stage is not None:
                expected = case.expected_stage[index]
                turn["stage_check"] = {"expected": expected, "passed": state.stage == expected}
            if case.expected_booking_status is not None:
                expected = case.expected_booking_status[index]
                actual = state.booking_operation.status if state.booking_operation else None
                turn["booking_check"] = {"expected": expected, "passed": actual == expected}
        if calendar is not None:
            turn["calendar"] = calendar.snapshot()
        if case.expected_turns is not None and (expected_turn := case.expected_turns[index]):
            turn["checks"] = check_turn(expected_turn, state, turn, turns)
        # A protected booking may return its saved status after model/domain validation
        # failed. That fallback does not accept the latest message into history.
        turn["interpretation_unavailable"] = (
            state is None or len(state.messages) == previous_messages
        )
        turn["system_prompt"] = llm.last_system
        turn["latency_ms"] = round((time.perf_counter() - start) * 1000)
        turns.append(turn)
        if execution_status == "error":
            break  # Later turns depend on the failed reply; continue with the next case.

    return {
        "id": case.id,
        "conversation_id": conversation_id,
        "criteria": case.criteria,
        "execution_status": execution_status,
        "review": {"verdict": "pending", "reason": ""},
        "turns": turns,
    }


def check_turn(
    expected: ExpectedTurn, state: ConversationState | None, turn: dict, previous: list[dict]
) -> dict:
    operation = state.booking_operation if state is not None else None
    actual = {
        "language": turn.get("decision", {}).get("language"),
        "calendar": turn.get("calendar"),
        "candidate_count": len(state.candidate_slots) if state is not None else None,
        "cancellation_pending": state.cancellation_proposal is not None
        if state is not None
        else None,
        "cancellation_status": operation.cancellation_status if operation is not None else None,
    }
    dates = state.date_preference if state is not None else None
    times = state.time_preference if state is not None else None
    preferences = ExpectedPreferences(
        service_id=state.service_id if state is not None else None,
        dentist_id=state.dentist_preference.dentist_id if state is not None else None,
        start_date=dates.start_date if dates is not None else None,
        end_date=dates.end_date if dates is not None else None,
        start_time=times.start_time if times is not None else None,
        end_time=times.end_time if times is not None else None,
    ).model_dump(mode="json")
    checks = {}
    for key, value in expected.model_dump(exclude_unset=True, mode="json").items():
        if key == "preferences" and value is not None:
            observed = {field: preferences[field] for field in value} if state is not None else None
        elif key == "same_booking_as" and value is not None:
            original = previous[value - 1].get("state", {}).get("booking_operation")
            observed = (
                value
                if operation is not None
                and original is not None
                and operation.event_id is not None
                and original["operation_id"] == str(operation.operation_id)
                and original["event_id"] == operation.event_id
                else None
            )
        else:
            observed = actual.get(key)
        checks[key] = {"expected": value, "actual": observed, "passed": observed == value}
    return checks


def git_output(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New JSON report path; never overwrite a run")
    parser.add_argument("--cases", type=Path, default=CASES_PATH, help="Scenario YAML to run")
    args = parser.parse_args()
    started_at = datetime.now(UTC)
    output = args.output or (ROOT / "evals" / "results" / f"{started_at:%Y%m%dT%H%M%S%fZ}.json")
    # Validate all cases before constructing a live client or making a paid call.
    suite = EvalSuite.model_validate(yaml.safe_load(args.cases.read_text(encoding="utf-8")))
    settings = Settings()
    config = load_clinic_config()
    dentists = {dentist.id for dentist in config.dentists}
    if any(case.busy.keys() - dentists for case in suite.cases):
        parser.error("busy fixtures must use configured dentist IDs")
    system_prompt = build_system_prompt(config)
    llm = RecordingLLM(build_claude_client(settings))
    scheduling = load_scheduling_config()
    clock = (lambda: suite.clinic_now) if suite.clinic_now is not None else None
    report = {
        "started_at": started_at.isoformat(),
        "git_revision": git_output("rev-parse", "HEAD"),
        "git_status": git_output("status", "--short"),
        "settings": {
            "requested_model": settings.llm_model,
            "effort": settings.llm_effort,
            "max_tokens": settings.llm_max_tokens,
            "timeout_seconds": settings.llm_timeout_seconds,
            "max_retries": settings.llm_max_retries,
        },
        "system_prompt": system_prompt,
        "calendar": {
            "mode": "mock",
            "initial_state": "fresh_per_case_with_optional_busy_fixtures",
            "scheduling_policy": scheduling.model_dump(),
        },
        "output_schema": AssistantDecision.model_json_schema(),
        "escalation_templates": yaml.safe_load(TEMPLATES_PATH.read_text(encoding="utf-8")),
        "suite": suite.model_dump(mode="json"),
        "cases": [],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    # Reserve the path before any paid calls; an existing report is never overwritten.
    with output.open("x", encoding="utf-8") as handle:

        def save_report() -> None:
            handle.seek(0)
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.truncate()
            handle.flush()

        save_report()
        print(f"Model: {settings.llm_model}; effort: {settings.llm_effort}", flush=True)
        print(f"Report: {output}", flush=True)
        for case in suite.cases:
            print(f"Running {case.id} ({len(case.messages)} turns)...", flush=True)
            calendar = EvaluationCalendar(
                {dentist: case.busy.get(dentist, []) for dentist in dentists}
            )
            service = ConversationService(
                llm,
                system_prompt,
                EscalationService(config.emergency),
                config,
                clock=clock,
                availability=AvailabilityService(config, calendar, scheduling),
                booking=BookingService(config, calendar, scheduling, clock=clock),
            )
            result = run_case(case, service, llm, calendar)
            report["cases"].append(result)
            save_report()  # Keep completed cases if a later call is interrupted.
            print(f"  {result['execution_status']}; manual review pending", flush=True)
        report["finished_at"] = datetime.now(UTC).isoformat()
        save_report()
    errors = sum(case["execution_status"] == "error" for case in report["cases"])
    print(f"Collected {len(report['cases'])} cases; {errors} execution errors. Review required.")
    mismatches = 0
    for label, key in (
        ("Escalation", "escalation_check"),
        ("Stage", "stage_check"),
        ("Booking", "booking_check"),
    ):
        checks = [
            turn[key]["passed"] for case in report["cases"] for turn in case["turns"] if key in turn
        ]
        mismatches += len(checks) - sum(checks)
        if checks:
            print(f"{label} checks matched: {sum(checks)}/{len(checks)}.")
    extra_checks = [
        check["passed"]
        for case in report["cases"]
        for turn in case["turns"]
        for check in turn.get("checks", {}).values()
    ]
    if extra_checks:
        print(f"Additional checks matched: {sum(extra_checks)}/{len(extra_checks)}.")
    unavailable = sum(
        turn["interpretation_unavailable"]
        for case in report["cases"]
        for turn in case["turns"]
        if "error" not in turn
    )
    if unavailable:
        print(f"Interpretation unavailable on {unavailable} turn(s).")
    return 1 if errors or mismatches or unavailable or not all(extra_checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
