"""Exercise the HTTP entry point against real PostgreSQL in an isolated schema."""

import logging
import os
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from app import main
from app.core.settings import Settings
from app.llm.client import ChatMessage
from app.persistence.conversations import ConversationStorageError, PostgresConversationStore
from app.schemas.appointment import (
    AppointmentSlot,
    BookingProposal,
    ConfirmationUpdate,
    DatePreference,
    DatePreferenceUpdate,
    DentistPreferenceUpdate,
    ServicePreferenceUpdate,
    SlotSelectionUpdate,
    TimePreference,
    TimePreferenceUpdate,
)
from app.schemas.booking import BookingOperation, CancellationUpdate, RescheduleUpdate
from app.schemas.calendar import TimeInterval
from app.schemas.conversation import ConversationState
from app.services.booking.service import BookingService
from app.services.booking.turn import BookingTurnService
from app.services.calendars.calendar import CalendarError, CalendarWriteUnknown, MockCalendarService
from app.services.conversation import ConversationService


@pytest.fixture
def postgres_url(monkeypatch, fake_llm):
    if not (dsn := os.getenv("TEST_CONVERSATION_DATABASE_URL")):
        pytest.skip("Set TEST_CONVERSATION_DATABASE_URL to run PostgreSQL integration tests")
    schema = f"dentist_test_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            url = make_conninfo(dsn, options=f"-c search_path={schema}")
            monkeypatch.setenv("CONVERSATION_DATABASE_URL", url)
            monkeypatch.setenv("GOOGLE_CALENDAR_TEST_CALENDARS", "{}")
            monkeypatch.setenv("GOOGLE_CALENDAR_CLIENT_ID", "")
            monkeypatch.setattr(main, "Settings", partial(Settings, _env_file=None))
            monkeypatch.setattr(main, "build_claude_client", lambda settings: fake_llm)
            yield url
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def send(client, conversation_id, message):
    response = client.post("/chat", json={"conversation_id": conversation_id, "message": message})
    assert response.status_code == 200, response.text
    return response.json()["reply"]


def test_chat_resumes_draft_history_and_checkpoint_after_api_restart(postgres_url, fake_llm):
    conversation_id = "restart-demo"
    fake_llm.intent = "booking"
    fake_llm.service_update = ServicePreferenceUpdate(action="set", service_id="cleaning")
    with TestClient(main.app) as client:
        first_reply = send(client, conversation_id, "Quero uma limpeza")
        assert "preferência por um dentista" in first_reply

    fake_llm.service_update = None
    fake_llm.dentist_update = DentistPreferenceUpdate(action="any", dentist_id=None)
    with TestClient(main.app) as client:
        graph = main.app.state.conversation_service._graph
        checkpoint = graph.get_state({"configurable": {"thread_id": conversation_id}})
        assert checkpoint.values == {"language": "pt"}
        assert send(client, conversation_id, "Qualquer dentista").startswith("Qual data")
        assert fake_llm.calls[-1][1] == [
            ChatMessage("user", "Quero uma limpeza"),
            ChatMessage("assistant", first_reply),
            ChatMessage("user", "Qualquer dentista"),
        ]
        assert "Qual serviço" in send(client, "different-chat", "Qualquer dentista")

    with PostgresConversationStore(postgres_url).turn(conversation_id) as (state, _):
        assert state.service_id == "cleaning"
        assert state.dentist_preference.kind == "any"
        assert len(state.messages) == 4


@pytest.mark.parametrize("with_patient", [False, True])
def test_interrupted_calendar_write_reuses_saved_operation(
    postgres_url, fake_llm, monkeypatch, fixed_clock, clinic_config, with_patient, caplog
):
    conversation_id = "restart-after-write"
    conversation_key = conversation_id
    patient_id = None
    patient_headers = {}
    other_patient_headers = {}
    # Recreate the API and booking service while the calendar provider retains its event.
    calendar = MockCalendarService({dentist.id: [] for dentist in clinic_config.dentists})
    writes = []
    create_event = calendar.create_event

    def record_create(*, operation_id, slot):
        with psycopg.connect(postgres_url) as conn:
            saved = conn.execute(
                """
                SELECT conversation_id, patient_id, dentist_id, service_id, starts_at, ends_at,
                    calendar_event_id, status FROM appointments WHERE operation_id = %s
                """,
                (operation_id,),
            ).fetchone()
            assert saved == (
                conversation_key,
                patient_id,
                slot.dentist_id,
                slot.service_id,
                slot.interval.start,
                slot.interval.end,
                None,
                "in_progress",
            )
        writes.append(operation_id)
        return create_event(operation_id=operation_id, slot=slot)

    complete = BookingTurnService.complete

    def interrupt_after_create(self, state, result, outcome, **kwargs):
        completed = complete(self, state, result, outcome, **kwargs)
        if outcome.booking_action == "execute":
            raise RuntimeError("simulated interruption before saving the final reply")
        return completed

    original_turn = PostgresConversationStore.turn

    @contextmanager
    def turn_with_failed_save(self, conversation_id, **kwargs):
        def fail_save():
            raise ConversationStorageError("simulated storage failure")

        with original_turn(self, conversation_id, **kwargs) as (state, _):
            yield state, fail_save

    monkeypatch.setattr(calendar, "create_event", record_create)
    monkeypatch.setattr(main, "MockCalendarService", lambda slots: calendar)
    monkeypatch.setattr(
        main, "ConversationService", partial(ConversationService, clock=fixed_clock)
    )
    monkeypatch.setattr(main, "BookingService", partial(BookingService, clock=fixed_clock))
    fake_llm.intent = "booking"
    fake_llm.service_update = ServicePreferenceUpdate(action="set", service_id="cleaning")
    fake_llm.dentist_update = DentistPreferenceUpdate(action="any", dentist_id=None)
    fake_llm.date_update = DatePreferenceUpdate(
        action="set",
        date_range=DatePreference(start_date="2026-11-19", end_date="2026-11-19"),
    )
    fake_llm.time_update = TimePreferenceUpdate(
        action="set", preference=TimePreference(kind="morning", start_time=None, end_time=None)
    )
    store = PostgresConversationStore(postgres_url)
    with TestClient(main.app, raise_server_exceptions=False, client=("127.0.0.1", 53000)) as client:
        if with_patient:
            with caplog.at_level(logging.INFO, logger="app.api.patients"):
                profile = client.post("/demo-patients", json={"display_name": "Lia Demo"})
            assert profile.status_code == 201
            assert caplog.messages.count("demo_patient action=create outcome=ok") == 1
            token = profile.json()["session_token"]
            patient_id, display_name = main.app.state.demo_patients.find_session(token)
            assert display_name == "Lia Demo"
            assert profile.json()["patient_id"] == str(patient_id)
            patient_headers = {"X-Patient-Session": token}
            other_profile = client.post("/demo-patients", json={"display_name": "Lia Demo"})
            other_patient_headers = {"X-Patient-Session": other_profile.json()["session_token"]}
            other_patient_id = other_profile.json()["patient_id"]
            assert other_patient_id != str(patient_id)
            assert client.get("/demo-patients").json() == [
                {"patient_id": profile_id, "display_name": "Lia Demo"}
                for profile_id in sorted((str(patient_id), other_patient_id))
            ]
            client.headers.update(patient_headers)
            assert client.get("/demo-patients/appointments").json() == []
        send(client, conversation_id, "Limpeza quinta de manhã com qualquer dentista")
        if with_patient:
            with psycopg.connect(postgres_url) as conn:
                conversation_key = conn.execute(
                    "SELECT conversation_id FROM dentist_conversations WHERE patient_id = %s",
                    (patient_id,),
                ).fetchone()[0]
        for field in ("service_update", "dentist_update", "date_update", "time_update"):
            setattr(fake_llm, field, None)
        fake_llm.slot_update = SlotSelectionUpdate(action="set", option_number=1)
        send(client, conversation_id, "A primeira opção")
        with store.turn(conversation_key, patient_id=patient_id) as (state, _):
            proposal_id = state.booking_proposal.proposal_id
        fake_llm.slot_update = None
        fake_llm.confirmation_update = ConfirmationUpdate(action="confirm", proposal_id=proposal_id)
        confirmation = {"conversation_id": conversation_id, "message": "Sim, confirmo"}
        with monkeypatch.context() as patch:
            patch.setattr(PostgresConversationStore, "turn", turn_with_failed_save)
            assert client.post("/chat", json=confirmation).status_code == 503
        failures = [
            message for message in caplog.messages if "reason=conversation_storage" in message
        ]
        [line] = failures
        assert "outcome=error" in line
        assert "nodes=interpret_and_triage,handle_scheduling" in line
        assert "storage=postgres" in line and "booking_action=execute" in line
        assert writes == []

        with monkeypatch.context() as patch:
            patch.setattr(BookingTurnService, "complete", interrupt_after_create)
            response = client.post("/chat", json=confirmation)
            assert response.status_code == 500

    with store.turn(conversation_key, patient_id=patient_id) as (state, _):
        operation = state.booking_operation
        assert operation.status == "in_progress"
        assert writes == [operation.operation_id]
        assert len(state.messages) == 4

    fake_llm.confirmation_update = None
    with TestClient(main.app, client=("127.0.0.1", 53000), headers=patient_headers) as client:
        assert operation.reference in send(client, conversation_id, "Minha consulta foi marcada?")
        if with_patient:
            profile = client.get("/demo-patients/me")
            assert profile.json() == {"patient_id": str(patient_id), "display_name": "Lia Demo"}
            assert profile.headers["Cache-Control"] == "no-store"
            assert client.get("/demo-patients/me", headers=other_patient_headers).json() == {
                "patient_id": other_patient_id,
                "display_name": "Lia Demo",
            }
            assert (
                client.get("/demo-patients/me", headers={"X-Patient-Session": "a" * 43}).status_code
                == 401
            )
            appointments = client.get("/demo-patients/appointments").json()
            assert [(row["reference"], row["status"]) for row in appointments] == [
                (operation.reference, "verified")
            ]
        with psycopg.connect(postgres_url) as conn:
            assert conn.execute(
                "SELECT operation_id, status, calendar_event_id FROM appointments"
            ).fetchone()[:2] == (operation.operation_id, "verified")
            snapshot = conn.execute("SELECT state FROM dentist_conversations").fetchone()[0]
            assert snapshot["booking_operation_id"] == str(operation.operation_id)
            assert snapshot["completed_booking_ids"] == []
            assert {"booking_operation", "completed_bookings"}.isdisjoint(snapshot)

        fake_llm.intent = "other"
        fake_llm.cancellation_update = CancellationUpdate(
            action="request", reference_id=operation.operation_id
        )
        send(client, conversation_id, "Quero cancelar minha consulta")
        with store.turn(conversation_key, patient_id=patient_id) as (state, _):
            fake_llm.cancellation_update = CancellationUpdate(
                action="confirm", reference_id=state.cancellation_proposal.proposal_id
            )
        send(client, conversation_id, "Confirmo o cancelamento")

        if with_patient:
            assert client.get("/demo-patients/appointments").json()[0]["status"] == "cancelled"
            assert (
                client.get("/demo-patients/appointments", headers=other_patient_headers).json()
                == []
            )
            assert (
                client.get(
                    "/demo-patients/appointments", headers={"X-Patient-Session": "a" * 43}
                ).status_code
                == 401
            )
            unknown_event = uuid4()
            ids = [operation.operation_id, unknown_event]
            assert store.visible_calendar_operations(patient_id, ids) == {operation.operation_id}
            assert store.visible_calendar_operations(None, ids) == {unknown_event}
            fake_llm.cancellation_update = None
            response = client.post(
                "/chat",
                json={"conversation_id": conversation_id, "message": "Olá"},
                headers=other_patient_headers,
            )
            assert response.status_code == 200
            assert fake_llm.calls[-1][1] == [ChatMessage("user", "Olá")]
            assert all("Lia Demo" not in prompt for prompt, _ in fake_llm.calls)

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute(
            "SELECT operation_id, status, cancellation_status FROM appointments"
        ).fetchall() == [(operation.operation_id, "verified", "cancelled")]
    with store.turn(conversation_key, patient_id=patient_id) as (state, _):
        assert state.booking_operation.status == "verified"
        assert state.booking_operation.operation_id == operation.operation_id
        assert state.stage == "cancelled"
        assert writes == [operation.operation_id]


def test_startup_migrates_embedded_bookings_and_links_shared_records(postgres_url):
    slot = AppointmentSlot(
        dentist_id="ana",
        service_id="cleaning",
        interval=TimeInterval(start="2026-11-19T10:00:00-03:00", end="2026-11-19T10:30:00-03:00"),
    )
    booking = BookingOperation(
        status="verified", event_id="old-event", proposal=BookingProposal(slot=slot)
    )
    archived = booking.model_copy(
        update={"proposal": BookingProposal(slot=slot), "cancellation_status": "cancelled"}
    )
    with psycopg.connect(postgres_url) as conn:
        conn.execute(
            "CREATE TABLE dentist_conversations (conversation_id text PRIMARY KEY, state jsonb)"
        )
        for key, state in (
            ("original", ConversationState(stage="booked", booking_operation=booking)),
            ("recovered", ConversationState(completed_bookings=[archived])),
        ):
            conn.execute(
                "INSERT INTO dentist_conversations VALUES (%s, %s)",
                (key, Jsonb(state.model_dump(mode="json"))),
            )

    # A second startup runs against the migrated schema and snapshots.
    for _ in range(2):
        with TestClient(main.app) as client:
            assert client.get("/health").status_code == 200

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute(
            "SELECT operation_id, proposal_id, status, cancellation_status FROM appointments"
        ).fetchall() == [
            (booking.operation_id, booking.proposal.proposal_id, "verified", "cancelled")
        ]
        snapshots = dict(conn.execute("SELECT conversation_id, state FROM dentist_conversations"))
        assert snapshots["original"]["booking_operation_id"] == str(booking.operation_id)
        assert snapshots["recovered"]["completed_booking_ids"] == [str(booking.operation_id)]
        assert all(
            {"booking_operation", "completed_bookings"}.isdisjoint(snapshot)
            for snapshot in snapshots.values()
        )

    store = PostgresConversationStore(postgres_url)
    with store.turn("original") as (state, _):
        assert state.booking_operation.cancellation_status == "cancelled"
        assert state.stage == "cancelled"
    with store.turn("recovered") as (state, _):
        assert state.completed_bookings == [
            booking.model_copy(update={"cancellation_status": "cancelled"})
        ]


@pytest.mark.parametrize("interruption", ["none", "unreadable", "crash"])
def test_moves_only_owned_booking_and_recovers_the_same_event_after_restart(
    postgres_url, fake_llm, monkeypatch, fixed_clock, clinic_config, interruption, caplog
):
    caplog.set_level(logging.INFO, logger="app.services.conversation")
    calendar = MockCalendarService({dentist.id: [] for dentist in clinic_config.dentists})
    monkeypatch.setattr(main, "MockCalendarService", lambda _: calendar)
    monkeypatch.setattr(
        main, "ConversationService", partial(ConversationService, clock=fixed_clock)
    )
    monkeypatch.setattr(main, "BookingService", partial(BookingService, clock=fixed_clock))
    fake_llm.language = "en"
    store = PostgresConversationStore(postgres_url)
    writes = []
    move = calendar.reschedule_event
    read = calendar.get_event
    unreadable = False

    def get_event(**kwargs):
        nonlocal unreadable
        if unreadable:
            unreadable = False
            raise CalendarError("simulated lost read-back")
        return read(**kwargs)

    def record_move(expected, target):
        nonlocal unreadable
        row = store.patient_appointments(patient_id)[0]
        assert row.proposal == original.proposal
        assert row.pending_reschedule.target.interval == target
        assert row.event_id == expected.event_id
        writes.append(target)
        move(expected, target)
        if interruption == "unreadable":
            unreadable = True
            raise CalendarWriteUnknown("simulated lost write reply")

    monkeypatch.setattr(calendar, "reschedule_event", record_move)
    monkeypatch.setattr(calendar, "get_event", get_event)

    def key(conversation):
        digest = sha256(f"{patient_id.hex}:{conversation}".encode()).hexdigest()
        return f"patient:{digest}"

    def request(start):
        return RescheduleUpdate(
            action="request", booking_reference=original.reference, day="2026-11-19", start=start
        )

    def proposal_id(conversation):
        with store.turn(key(conversation), patient_id=patient_id) as (state, _):
            return state.reschedule_proposal.proposal_id

    with TestClient(main.app, client=("127.0.0.1", 53000), raise_server_exceptions=False) as client:
        owner = client.post("/demo-patients", json={"display_name": "Demo Owner"}).json()
        other = client.post("/demo-patients", json={"display_name": "Another Demo"}).json()
        patient_id = UUID(owner["patient_id"])
        session = {"X-Patient-Session": owner["session_token"]}
        slot = AppointmentSlot(
            dentist_id="ana",
            service_id="cleaning",
            interval=TimeInterval(
                start="2026-11-19T10:00:00-03:00", end="2026-11-19T10:45:00-03:00"
            ),
        )
        operation_id = uuid4()
        event = calendar.create_event(operation_id=operation_id, slot=slot)
        original = BookingOperation(
            operation_id=operation_id,
            status="verified",
            event_id=event.event_id,
            proposal=BookingProposal(slot=slot),
        )
        with store.turn(key("original"), patient_id=patient_id) as (state, save):
            state.stage = "booked"
            state.booking_operation = original
            save()

        fake_llm.reschedule_update = request("14:00:00")
        assert "Open your demo patient profile" in send(client, "guest", "Move it")
        client.headers.update({"X-Patient-Session": other["session_token"]})
        assert "couldn't find" in send(client, "other", "Move that demo reference")
        client.headers.update(session)
        fake_llm.reschedule_update = None
        fake_llm.cancellation_update = CancellationUpdate(
            action="request", reference_id=operation_id
        )
        assert "Do you confirm cancelling" in send(client, "original", "Cancel my booking")
        with store.turn(key("original"), patient_id=patient_id) as (state, _):
            old_cancellation = state.cancellation_proposal.proposal_id
        fake_llm.cancellation_update = None

        fake_llm.reschedule_update = request("14:00:00")
        reply = send(client, "move", "Move my booking to 14:00")
        assert "Do you confirm moving" in reply and original.reference in reply
        assert "10:00:00-03:00" in reply and "14:00:00-03:00" in reply and not writes
        first = proposal_id("move")
        blocked = calendar.create_event(
            operation_id=uuid4(),
            slot=slot.model_copy(
                update={
                    "interval": TimeInterval(
                        start="2026-11-19T14:00:00-03:00", end="2026-11-19T14:45:00-03:00"
                    )
                }
            ),
        )
        fake_llm.reschedule_update = RescheduleUpdate(action="confirm", proposal_id=first)
        assert "no longer available" in send(client, "move", "Yes, confirm the move")
        assert not writes
        calendar.cancel_event(blocked)

        fake_llm.reschedule_update = request("15:00:00")
        assert "15:00:00-03:00" in send(client, "move", "Try 15:00 instead")
        approved = proposal_id("move")
        fake_llm.reschedule_update = RescheduleUpdate(action="confirm", proposal_id=first)
        assert "confirm the summary" in send(client, "move", "Confirm the old time")
        assert not writes
        fake_llm.reschedule_update = RescheduleUpdate(action="confirm", proposal_id=approved)
        if interruption == "crash":
            complete = BookingTurnService.complete

            def interrupt(self, *args, **kwargs):
                complete(self, *args, **kwargs)
                raise RuntimeError("simulated crash between read-back and final save")

            with monkeypatch.context() as patch:
                patch.setattr(BookingTurnService, "complete", interrupt)
                response = client.post(
                    "/chat", json={"conversation_id": "move", "message": "Confirm"}
                )
                assert response.status_code == 500
        else:
            reply = send(client, "move", "Confirm the exact new summary")
            assert ("still being verified" in reply) == (interruption == "unreadable")
            assert ("Reschedule verified" in reply) == (interruption == "none")
            expected = "pending" if interruption == "unreadable" else "moved"
            assert f"booking_outcome=reschedule_{expected} reschedule_action=confirm" in caplog.text
        assert len(writes) == 1
        appointments = client.get("/demo-patients/appointments").json()
        assert appointments[0]["status"] == (
            "verified" if interruption == "none" else "rescheduling_pending"
        )
        assert len(appointments) == 1

    with TestClient(main.app, client=("127.0.0.1", 53000), headers=session) as client:
        fake_llm.reschedule_update = RescheduleUpdate(
            action="status", booking_reference=original.reference
        )
        reply = send(client, "fresh-chat", "Check the reschedule")
        assert "15:00:00-03:00" in reply
        assert ("Reschedule verified" in reply) == (interruption != "none")
        if interruption != "none":
            assert "booking_outcome=reschedule_moved reschedule_action=status" in caplog.text
        assert len(writes) == 1
        row = store.patient_appointments(patient_id)[0]
        changed = calendar.get_event(dentist_id="ana", operation_id=operation_id)
        assert changed.event_id == row.event_id == event.event_id
        assert changed.interval == row.proposal.slot.interval == writes[0]
        assert row.proposal.proposal_id == approved and row.pending_reschedule is None
        assert calendar.get_busy_intervals("ana", slot.interval) == []
        assert calendar.get_busy_intervals("ana", changed.interval) == [changed.interval]
        fake_llm.reschedule_update = None
        fake_llm.cancellation_update = CancellationUpdate(
            action="confirm", reference_id=old_cancellation
        )
        assert "request cancellation" in send(client, "original", "Confirm the old cancellation")
        assert calendar.get_event(dentist_id="ana", operation_id=operation_id) == changed

        fake_llm.cancellation_update = CancellationUpdate(
            action="request", reference_id=operation_id
        )
        assert "15:00:00-03:00" in send(client, "original", "Cancel the updated booking")
        with store.turn(key("original"), patient_id=patient_id) as (state, _):
            fake_llm.cancellation_update = CancellationUpdate(
                action="confirm", reference_id=state.cancellation_proposal.proposal_id
            )
        assert "Cancellation verified" in send(client, "original", "Confirm this cancellation")
        assert calendar.is_event_cancelled(changed)
        assert store.patient_appointments(patient_id)[0].cancellation_status == "cancelled"
