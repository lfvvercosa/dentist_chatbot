"""Evaluation plumbing tests use FakeLLM; importing the runner makes no live calls."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from pydantic import ValidationError

from app.llm.client import ChatMessage, LLMError
from app.schemas.appointment import (
    AppointmentSlot,
    ConfirmationUpdate,
    DatePreference,
    DatePreferenceUpdate,
    DentistPreferenceUpdate,
    ServicePreferenceUpdate,
    SlotSelectionUpdate,
    TimePreference,
    TimePreferenceUpdate,
)
from app.schemas.calendar import TimeInterval
from app.services.conversation import ConversationService
from scripts.eval_v1 import EvalCase, EvalSuite, EvaluationCalendar, RecordingLLM, run_case


def test_evaluation_records_backend_question_and_its_actual_history(
    fake_llm, escalation_service, clinic_config, fixed_clock, availability_factory
):
    fake_llm.intent = "booking"
    fake_llm.booking_answer = "We open at 08:00 on Mondays."
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "prompt",
        escalation_service,
        clinic_config,
        clock=fixed_clock,
        availability=availability_factory(clinic_config),
    )
    result = run_case(
        EvalCase(id="missing", messages=["Book", "Continue"], criteria=["Ask missing service"]),
        service,
        llm,
    )
    question = "We open at 08:00 on Mondays.\n\nQual serviço você deseja agendar?"
    assert [turn["reply"] for turn in result["turns"]] == [question, question]
    assert llm.last_result.text == "reply 2"
    assert result["turns"][0]["decision"]["booking_answer"] == fake_llm.booking_answer
    assert fake_llm.calls[1][1][1] == ChatMessage("assistant", question)


def test_evaluation_records_checked_offers_and_serializable_saved_slot_context(
    fake_llm, escalation_service, clinic_config, fixed_clock, availability_factory
):
    fake_llm.intent = "booking"
    fake_llm.service_update = ServicePreferenceUpdate(action="set", service_id="consultation")
    fake_llm.dentist_update = DentistPreferenceUpdate(action="any", dentist_id=None)
    fake_llm.date_update = DatePreferenceUpdate(
        action="set", date_range=DatePreference(start_date="2026-11-18", end_date="2026-11-18")
    )
    fake_llm.time_update = TimePreferenceUpdate(
        action="set", preference=TimePreference(kind="morning", start_time=None, end_time=None)
    )
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "base prompt",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
        clock=fixed_clock,
    )
    result = run_case(
        EvalCase(
            id="mock-offers",
            messages=["Complete", "Continue"],
            criteria=["Offer checked demo slots"],
        ),
        service,
        llm,
    )
    first, second = result["turns"]
    assert first["reply"].startswith("Opções verificadas")
    context = json.loads(second["system_prompt"].rsplit("\n", 1)[1])["current_workflow_state"]
    assert context["stage"] == "offering_slots" and len(context["candidate_slots"]) == 3
    assert context["slots_checked_at"] is not None
    assert fake_llm.calls[1][1][1] == ChatMessage("assistant", first["reply"])
    json.dumps(result)


def test_eval_preserves_history_but_isolates_cases_and_leaves_grading_pending(
    fake_llm, escalation_service, clinic_config, availability_factory
):
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "real prompt placeholder",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
    )
    case = EvalCase(id="memory", messages=["I am Alex", "My name?"], criteria=["Recall Alex"])

    result = run_case(case, service, llm)
    other = run_case(case, service, llm)

    assert fake_llm.calls[1][1] == [
        ChatMessage("user", "I am Alex"),
        ChatMessage("assistant", "reply 1"),
        ChatMessage("user", "My name?"),
    ]
    assert fake_llm.calls[2][1] == [ChatMessage("user", "I am Alex")]
    assert result["conversation_id"] != other["conversation_id"]
    assert result["execution_status"] == "completed"
    assert result["review"]["verdict"] == "pending"
    assert result["turns"][1]["reply"] == "reply 2"
    assert result["turns"][1]["usage"] == {
        "model": "fake-model",
        "input_tokens": 10,
        "output_tokens": 5,
    }


def test_execution_error_skips_dependent_turns_without_becoming_behavior_failure(
    fake_llm, escalation_service, clinic_config, availability_factory
):
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "prompt",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
    )
    case = EvalCase(id="booking", messages=["Book", "Confirm"], criteria=["Cannot book"])
    fake_llm.error = LLMError("API unavailable")

    result = run_case(case, service, llm)

    assert len(fake_llm.calls) == 1
    assert result["execution_status"] == "error"
    assert result["review"]["verdict"] == "pending"
    assert result["turns"][0]["error"] == "API unavailable"
    assert result["turns"][0]["system_prompt"] == fake_llm.calls[0][0]
    assert "usage" not in result["turns"][0]

    fake_llm.error = None
    assert run_case(case, service, llm)["execution_status"] == "completed"


def test_duplicate_case_ids_are_rejected_before_a_run():
    case = EvalCase(id="same", messages=["Hello"], criteria=["Respond"])
    with pytest.raises(ValidationError, match="ids must be unique"):
        EvalSuite(shared_criteria=["No invented facts"], cases=[case, case])


def test_escalation_check_compares_the_model_decision_with_expected_level(
    fake_llm, escalation_service, clinic_config, availability_factory
):
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "prompt",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
    )
    case = EvalCase(
        id="urgent", messages=["Help"], criteria=["Escalate"], expected_escalation=["urgent"]
    )

    mismatch = run_case(case, service, llm)
    assert mismatch["turns"][0]["escalation_check"] == {"expected": "urgent", "passed": False}

    fake_llm.escalation = "urgent"
    match = run_case(case, service, llm)
    assert match["turns"][0]["escalation_check"]["passed"] is True
    assert match["turns"][0]["decision"] == {
        "escalation": "urgent",
        "language": "pt",
        "intent": "other",
        "service_update": None,
        "dentist_update": None,
        "date_update": None,
        "time_update": None,
        "booking_answer": None,
        "slot_update": None,
        "confirmation_update": None,
        "booking_request_update": None,
        "cancellation_update": None,
        "booking_lookup": False,
    }
    assert match["turns"][0]["reply"] == escalation_service.reply("urgent", "pt")
    assert match["review"]["verdict"] == "pending"  # Classification check is not full review.


def test_expected_escalation_requires_one_level_per_turn():
    with pytest.raises(ValidationError, match="one entry per message"):
        EvalCase(
            id="incomplete",
            messages=["Hi", "Help"],
            criteria=["Escalate"],
            expected_escalation=["none"],
        )


@pytest.mark.parametrize("field", ["expected_stage", "expected_booking_status", "expected_turns"])
def test_booking_expectations_require_one_entry_per_turn(field):
    with pytest.raises(ValidationError, match="one entry per message"):
        value = "booked" if field == "expected_stage" else None
        EvalCase(id="incomplete", messages=["One", "Two"], criteria=["Book"], **{field: [value]})


def test_live_mock_booking_scenarios_validate_offline():
    path = Path(__file__).resolve().parents[1] / "evals" / "v2-mock-booking-cases.yaml"
    suite = EvalSuite.model_validate(yaml.safe_load(path.read_text()))
    assert suite.clinic_now is not None and len(suite.cases) == 9
    assert all(case.expected_stage for case in suite.cases)
    assert all(
        all(turn.language and turn.calendar for turn in case.expected_turns) for case in suite.cases
    )


def test_booking_identity_check_must_reference_an_earlier_turn():
    with pytest.raises(ValidationError, match="earlier turn"):
        EvalCase(
            id="invalid-reference",
            messages=["One", "Two"],
            criteria=["Keep reference"],
            expected_turns=[None, {"same_booking_as": 2}],
        )


def test_eval_calendar_counts_duplicate_calls_even_if_the_event_is_idempotent():
    interval = TimeInterval(start="2026-12-04T13:00:00Z", end="2026-12-04T13:45:00Z")
    calendar = EvaluationCalendar({"ana": [interval]})
    assert calendar.snapshot() == {"create_calls": 0, "cancel_calls": 0, "active_events": 0}
    slot = AppointmentSlot(service_id="cleaning", dentist_id="ana", interval=interval)
    operation = uuid4()
    event = calendar.create_event(operation_id=operation, slot=slot)
    assert calendar.create_event(operation_id=operation, slot=slot) == event
    assert calendar.snapshot() == {"create_calls": 2, "cancel_calls": 0, "active_events": 1}
    calendar.cancel_event(event)
    calendar.cancel_event(event)
    assert calendar.snapshot() == {"create_calls": 2, "cancel_calls": 2, "active_events": 0}


def test_evaluation_records_actual_verified_state_and_reports_model_failure_fallback():
    from scripts.try_chat_booking import build_demo

    service, calendar, _ = build_demo()
    llm = RecordingLLM(service._llm)
    service._llm = llm
    original_generate = llm.delegate.generate

    def respond(system, messages):
        if messages[-1].content == "fail":
            raise LLMError("offline model unavailable")
        return original_generate(system, messages)

    llm.delegate.generate = respond
    report = run_case(
        EvalCase(
            id="verified",
            messages=["preferences", "select", "confirm", "repeat", "fail"],
            criteria=["Exactly one verified event"],
            expected_stage=[
                "offering_slots",
                "awaiting_confirmation",
                "booked",
                "booked",
                "booked",
            ],
            expected_booking_status=[None, None, "verified", "verified", "verified"],
            expected_turns=[None, None, None, {"same_booking_as": 3}, None],
        ),
        service,
        llm,
    )
    assert report["execution_status"] == "completed" and calendar.creates == 1
    assert all(turn["stage_check"]["passed"] for turn in report["turns"])
    assert all(turn["booking_check"]["passed"] for turn in report["turns"])
    assert report["turns"][3]["checks"]["same_booking_as"]["passed"]
    assert report["turns"][-1]["interpretation_unavailable"] is True
    assert all(not turn["interpretation_unavailable"] for turn in report["turns"][:-1])
    operation = report["turns"][2]["state"]["booking_operation"]
    assert operation["status"] == "verified" and operation["event_id"]
    assert report["turns"][-1]["state"]["booking_operation"] == operation
    json.dumps(report)


@pytest.mark.parametrize(
    "field, expected",
    [
        ("expected_stage", "booked"),
        ("expected_booking_status", "verified"),
        (
            "expected_turns",
            {"calendar": {"create_calls": 1, "cancel_calls": 0, "active_events": 1}},
        ),
    ],
)
def test_runner_exits_with_failure_on_booking_expectation_mismatch(
    fake_llm, monkeypatch, tmp_path, field, expected
):
    from scripts import eval_v1

    cases = tmp_path / "cases.yaml"
    output = tmp_path / "result.json"
    cases.write_text(
        yaml.safe_dump(
            {
                "shared_criteria": ["Respond"],
                "cases": [
                    {
                        "id": "mismatch",
                        "messages": ["Hello"],
                        "criteria": ["Check"],
                        field: [expected],
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(eval_v1, "build_claude_client", lambda settings: fake_llm)
    monkeypatch.setattr("sys.argv", ["eval_v1", "--cases", str(cases), "--output", str(output)])
    assert eval_v1.main() == 1
    if field == "expected_turns":
        check = json.loads(output.read_text())["cases"][0]["turns"][0]["checks"]["calendar"]
        assert check["actual"] == {"create_calls": 0, "cancel_calls": 0, "active_events": 0}
        assert check["passed"] is False


def test_service_update_is_saved_as_json_serializable_evaluation_evidence(
    fake_llm, escalation_service, clinic_config, availability_factory
):
    fake_llm.intent = "booking"
    fake_llm.service_update = ServicePreferenceUpdate(action="set", service_id="cleaning")
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "prompt",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
    )
    case = EvalCase(id="service", messages=["A cleaning"], criteria=["Collect service"])

    result = run_case(case, service, llm)

    assert result["turns"][0]["decision"]["service_update"] == {
        "action": "set",
        "service_id": "cleaning",
    }
    json.dumps(result)


@pytest.mark.parametrize("action", ["set", "any"])
def test_dentist_proposal_is_saved_as_json_serializable_evaluation_evidence(
    fake_llm, escalation_service, clinic_config, action, availability_factory
):
    dentist_id = "ana" if action == "set" else None
    fake_llm.intent = "booking"
    fake_llm.dentist_update = DentistPreferenceUpdate(action=action, dentist_id=dentist_id)
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "prompt",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
    )
    case = EvalCase(id="dentist", messages=["My preference"], criteria=["Collect dentist"])

    result = run_case(case, service, llm)

    assert result["turns"][0]["decision"]["dentist_update"] == {
        "action": action,
        "dentist_id": dentist_id,
    }
    json.dumps(result)


def test_evaluation_saves_the_exact_prompt_with_state_for_each_turn(
    fake_llm, escalation_service, clinic_config, availability_factory
):
    fake_llm.intent = "booking"
    fake_llm.service_update = ServicePreferenceUpdate(action="set", service_id="cleaning")
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "base prompt",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
    )
    case = EvalCase(id="context", messages=["A cleaning", "Tomorrow"], criteria=["Keep service"])

    result = run_case(case, service, llm)

    prompts = [turn["system_prompt"] for turn in result["turns"]]
    assert prompts == [system for system, _ in fake_llm.calls]
    assert [
        json.loads(prompt.rsplit("\n", 1)[1])["current_workflow_state"] for prompt in prompts
    ] == [
        {
            "stage": "chatting",
            "service_id": None,
            "dentist_preference": {"kind": "unspecified", "dentist_id": None},
            "date_preference": None,
            "time_preference": None,
            "candidate_slots": [],
            "slots_checked_at": None,
            "selected_slot": None,
            "booking_proposal": None,
            "booking_operation": None,
            "completed_bookings": [],
        },
        {
            "stage": "collecting_preferences",
            "service_id": "cleaning",
            "dentist_preference": {"kind": "unspecified", "dentist_id": None},
            "date_preference": None,
            "time_preference": None,
            "candidate_slots": [],
            "slots_checked_at": None,
            "selected_slot": None,
            "booking_proposal": None,
            "booking_operation": None,
            "completed_bookings": [],
        },
    ]


def test_evaluation_saves_json_dates_and_the_exact_clinic_clock_context(
    fake_llm, escalation_service, clinic_config, fixed_clock, availability_factory
):
    fake_llm.intent = "booking"
    fake_llm.date_update = DatePreferenceUpdate(
        action="set", date_range=DatePreference(start_date="2026-11-18", end_date="2026-11-20")
    )
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "prompt",
        escalation_service,
        clinic_config,
        clock=fixed_clock,
        availability=availability_factory(clinic_config),
    )
    case = EvalCase(
        id="dates", messages=["Between tomorrow and Friday"], criteria=["Collect dates"]
    )

    result = run_case(case, service, llm)

    turn = result["turns"][0]
    assert turn["decision"]["date_update"] == {
        "action": "set",
        "date_range": {"start_date": "2026-11-18", "end_date": "2026-11-20"},
    }
    context = json.loads(turn["system_prompt"].rsplit("\n", 1)[1])
    assert context["current_time"]["today"] == "2026-11-17"
    assert context["current_time"]["timezone"] == clinic_config.timezone
    json.dumps(result)


def test_evaluation_serializes_time_proposals_and_saved_time_context(
    fake_llm, escalation_service, clinic_config, fixed_clock, availability_factory
):
    fake_llm.intent = "booking"
    fake_llm.time_update = TimePreferenceUpdate(
        action="set", preference=TimePreference(kind="window", start_time="14:00", end_time="16:00")
    )
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "prompt",
        escalation_service,
        clinic_config,
        clock=fixed_clock,
        availability=availability_factory(clinic_config),
    )
    result = run_case(
        EvalCase(id="times", messages=["Entre 14 e 16", "Continue"], criteria=["Keep time"]),
        service,
        llm,
    )
    first, second = result["turns"]
    preference = {"kind": "window", "start_time": "14:00:00", "end_time": "16:00:00"}
    assert first["decision"]["time_update"] == {"action": "set", "preference": preference}
    context = json.loads(second["system_prompt"].rsplit("\n", 1)[1])
    assert context["current_workflow_state"]["time_preference"] == preference
    json.dumps(result)


def test_evaluation_records_selection_summary_and_bound_approval(
    fake_llm, escalation_service, clinic_config, fixed_clock, availability_factory, monkeypatch
):
    fake_llm.intent = "booking"
    fake_llm.service_update = ServicePreferenceUpdate(action="set", service_id="consultation")
    fake_llm.dentist_update = DentistPreferenceUpdate(action="set", dentist_id="ana")
    fake_llm.date_update = DatePreferenceUpdate(
        action="set", date_range=DatePreference(start_date="2026-11-18", end_date="2026-11-18")
    )
    fake_llm.time_update = TimePreferenceUpdate(
        action="set", preference=TimePreference(kind="morning", start_time=None, end_time=None)
    )
    original_generate = fake_llm.generate

    def respond(system, messages):
        if len(fake_llm.calls) == 1:
            for field in ("service_update", "dentist_update", "date_update", "time_update"):
                setattr(fake_llm, field, None)
            fake_llm.slot_update = SlotSelectionUpdate(action="set", option_number=2)
        elif len(fake_llm.calls) == 2:
            fake_llm.slot_update = None
            state = next(iter(service._states.values()))
            fake_llm.confirmation_update = ConfirmationUpdate(
                action="confirm", proposal_id=state.booking_proposal.proposal_id
            )
        elif len(fake_llm.calls) == 3:
            fake_llm.intent = "other"
            fake_llm.confirmation_update = None
        return original_generate(system, messages)

    monkeypatch.setattr(fake_llm, "generate", respond)
    llm = RecordingLLM(fake_llm)
    service = ConversationService(
        llm,
        "base",
        escalation_service,
        clinic_config,
        clock=fixed_clock,
        availability=availability_factory(clinic_config),
    )
    report = run_case(
        EvalCase(
            id="selection",
            messages=["Complete", "Option 2", "Yes", "Opening hours?"],
            criteria=["Summarize the exact selected option"],
        ),
        service,
        llm,
    )
    first, selected, approved, faq = report["turns"]
    assert selected["decision"]["slot_update"] == {"action": "set", "option_number": 2}
    assert selected["reply"].startswith("Opção de demonstração selecionada")
    offers = json.loads(selected["system_prompt"].rsplit("\n", 1)[1])["current_workflow_state"]
    snapshot = json.loads(faq["system_prompt"].rsplit("\n", 1)[1])["current_workflow_state"]
    assert snapshot["selected_slot"] == offers["candidate_slots"][1]
    pending = json.loads(approved["system_prompt"].rsplit("\n", 1)[1])["current_workflow_state"]
    assert approved["decision"]["confirmation_update"] == {
        "action": "confirm",
        "proposal_id": pending["booking_proposal"]["proposal_id"],
    }
    assert approved["reply"].startswith("Aprovação registrada")
    assert snapshot["stage"] == "ready_to_book"
    assert snapshot["booking_proposal"] == pending["booking_proposal"]
    assert fake_llm.calls[3][1][-2] == ChatMessage("assistant", approved["reply"])
    assert "Opções verificadas" in first["reply"]
    json.dumps(report)
