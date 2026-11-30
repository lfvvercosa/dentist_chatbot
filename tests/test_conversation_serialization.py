"""Complete turns share a conversation lock, including failed turns and history commits."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event, Lock
from zoneinfo import ZoneInfo

import pytest

from app.llm.client import ChatMessage, LLMClient, LLMError, LLMResult
from app.schemas.appointment import DentistPreferenceUpdate, ServicePreferenceUpdate
from app.services.conversation import ConversationService


def decision(text, **updates):
    return LLMResult(text=text, model="offline", input_tokens=0, output_tokens=0, **updates)


class ControlledLLM(LLMClient):
    def __init__(self):
        self.responses = {}
        self.calls = {}
        self.block_message = None
        self.entered = Event()
        self.release = Event()
        self.trace_lock = Lock()

    def generate(self, system, messages):
        message = messages[-1].content
        with self.trace_lock:
            self.calls[message] = (system, list(messages))
        if message == self.block_message:
            self.entered.set()
            assert self.release.wait(5), "test did not release the model call"
        result = self.responses.get(message, decision(f"reply for {message}"))
        if isinstance(result, Exception):
            raise result
        return result


class ObservedLock:
    """A real lock with a signal when a second caller attempts entry; no timing guesses."""

    def __init__(self):
        self.lock = Lock()
        self.counter_lock = Lock()
        self.attempts = 0
        self.second_attempt = Event()

    def __enter__(self):
        with self.counter_lock:
            self.attempts += 1
            if self.attempts == 2:
                self.second_attempt.set()
        self.lock.acquire()
        return self

    def __exit__(self, *exc):
        self.lock.release()


@pytest.fixture
def setup_turns(clinic_config, escalation_service, availability_factory):
    llm = ControlledLLM()
    clock = [datetime(2026, 11, 20, 9, tzinfo=ZoneInfo(clinic_config.timezone))]
    service = ConversationService(
        llm,
        "offline system prompt",
        escalation_service,
        clinic_config,
        availability=availability_factory(clinic_config),
        clock=lambda: clock[0],
    )
    return service, llm, clock


def sent_context(llm, message):
    return json.loads(llm.calls[message][0].rsplit("\n", 1)[1])


def test_next_turn_waits_for_workflow_commit_then_uses_fresh_state_history_and_clock(
    setup_turns, monkeypatch
):
    service, llm, clock = setup_turns
    llm.responses["first"] = decision(
        "first proposed reply",
        intent="booking",
        service_update=ServicePreferenceUpdate(action="set", service_id="cleaning"),
    )
    llm.responses["second"] = decision(
        "second proposed reply",
        intent="booking",
        dentist_update=DentistPreferenceUpdate(action="set", dentist_id="ana"),
    )
    turn_lock = ObservedLock()
    service._turn_locks["one"] = turn_lock
    workflow_waiting, release_workflow = Event(), Event()
    process = service._workflow.process

    def paused_process(state, result, now):
        outcome = process(state, result, now)
        if result.text == "first proposed reply":
            workflow_waiting.set()
            assert release_workflow.wait(5), "test did not release the workflow"
        return outcome

    monkeypatch.setattr(service._workflow, "process", paused_process)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.handle_message, "one", "first")
        try:
            assert workflow_waiting.wait(5)
            second = pool.submit(service.handle_message, "one", "second")
            assert turn_lock.second_attempt.wait(5)
            assert set(llm.calls) == {"first"}
            assert service._states["one"].messages == []
            assert service._states["one"].service_id is None
            clock[0] += timedelta(days=1)
        finally:
            release_workflow.set()
        first_reply, second_reply = first.result(timeout=5), second.result(timeout=5)

    context = sent_context(llm, "second")
    assert context["current_time"]["local_datetime"] == clock[0].isoformat()
    assert context["current_workflow_state"]["service_id"] == "cleaning"
    assert context["current_workflow_state"]["stage"] == "collecting_preferences"
    assert first_reply != llm.responses["first"].text
    assert llm.calls["second"][1] == [
        ChatMessage("user", "first"),
        ChatMessage("assistant", first_reply),
        ChatMessage("user", "second"),
    ]
    state = service._states["one"]
    assert state.service_id == "cleaning" and state.dentist_preference.dentist_id == "ana"
    assert state.messages == [
        ChatMessage("user", "first"),
        ChatMessage("assistant", first_reply),
        ChatMessage("user", "second"),
        ChatMessage("assistant", second_reply),
    ]


@pytest.mark.parametrize("failure", ["llm", "validation", "unexpected"])
def test_failed_turn_releases_waiter_and_preserves_accepted_state_and_history(
    setup_turns, monkeypatch, failure
):
    service, llm, _ = setup_turns
    llm.responses["seed"] = decision(
        "seed proposed reply",
        intent="booking",
        service_update=ServicePreferenceUpdate(action="set", service_id="cleaning"),
    )
    seed_reply = service.handle_message("one", "seed")
    llm.block_message = "failure"
    llm.responses["failure"] = decision(
        "failure proposed reply",
        intent="booking",
        service_update=ServicePreferenceUpdate(action="set", service_id="consultation"),
        dentist_update=DentistPreferenceUpdate(action="set", dentist_id="unknown"),
    )
    expected_error = LLMError
    if failure == "llm":
        llm.responses["failure"] = LLMError("simulated provider failure")
    elif failure == "unexpected":
        expected_error = RuntimeError
        process = service._workflow.process

        def broken_process(state, result, now):
            if result.text == "failure proposed reply":
                raise RuntimeError("simulated workflow failure")
            return process(state, result, now)

        monkeypatch.setattr(service._workflow, "process", broken_process)
    turn_lock = ObservedLock()
    service._turn_locks["one"] = turn_lock
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.handle_message, "one", "failure")
        try:
            assert llm.entered.wait(5)
            second = pool.submit(service.handle_message, "one", "second")
            assert turn_lock.second_attempt.wait(5)
            assert "second" not in llm.calls
        finally:
            llm.release.set()
        with pytest.raises(expected_error):
            first.result(timeout=5)
        second_reply = second.result(timeout=5)
    assert llm.calls["second"][1] == [
        ChatMessage("user", "seed"),
        ChatMessage("assistant", seed_reply),
        ChatMessage("user", "second"),
    ]
    assert sent_context(llm, "second")["current_workflow_state"]["service_id"] == "cleaning"
    assert service._states["one"].service_id == "cleaning"
    assert service._states["one"].messages == [
        ChatMessage("user", "seed"),
        ChatMessage("assistant", seed_reply),
        ChatMessage("user", "second"),
        ChatMessage("assistant", second_reply),
    ]


def test_clock_failure_also_releases_conversation_lock(setup_turns, monkeypatch):
    service, llm, clock = setup_turns
    clock_entered, release_clock = Event(), Event()
    calls = 0

    def broken_first_clock():
        nonlocal calls
        calls += 1
        if calls == 1:
            clock_entered.set()
            assert release_clock.wait(5)
            raise ValueError("simulated clock failure")
        return clock[0]

    monkeypatch.setattr(service, "_clock", broken_first_clock)
    turn_lock = ObservedLock()
    service._turn_locks["one"] = turn_lock
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.handle_message, "one", "first")
        try:
            assert clock_entered.wait(5)
            second = pool.submit(service.handle_message, "one", "second")
            assert turn_lock.second_attempt.wait(5)
            assert llm.calls == {}
        finally:
            release_clock.set()
        with pytest.raises(ValueError, match="clock failure"):
            first.result(timeout=5)
        assert second.result(timeout=5) == "reply for second"
    assert llm.calls["second"][1] == [ChatMessage("user", "second")]
    assert len(service._states["one"].messages) == 2


def test_another_conversation_finishes_while_first_model_call_is_waiting(setup_turns):
    service, llm, _ = setup_turns
    llm.block_message = "first"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.handle_message, "one", "first")
        try:
            assert llm.entered.wait(5)
            other = pool.submit(service.handle_message, "two", "other")
            assert other.result(timeout=5) == "reply for other"
            assert not first.done()
            assert service._states["one"].messages == []
        finally:
            llm.release.set()
        assert first.result(timeout=5) == "reply for first"
    assert llm.calls["other"][1] == [ChatMessage("user", "other")]
    assert service._states["one"].messages == [
        ChatMessage("user", "first"),
        ChatMessage("assistant", "reply for first"),
    ]
    assert service._states["two"].messages == [
        ChatMessage("user", "other"),
        ChatMessage("assistant", "reply for other"),
    ]


def test_offline_demo_shows_history_state_and_independent_conversations(capsys):
    from scripts.try_conversation_serialization import main

    main()
    output = capsys.readouterr().out
    assert "Other conversation finished while first was waiting: True" in output
    assert "Same-conversation prompt history lengths: [1, 3]" in output
    assert "Second turn received saved service: True" in output
    assert "Second turn received actual preceding reply: True" in output
