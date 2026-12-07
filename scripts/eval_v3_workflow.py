"""Evaluate the durable V3 patient workflow through the local FastAPI app."""

import argparse
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from unittest.mock import patch
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app import main as api
from app.core.clinic_config import load_clinic_config
from app.core.settings import Settings
from app.llm.claude import ClaudeClient, build_claude_client
from app.llm.client import LLMClient, ResponseLanguage
from app.persistence.conversations import PostgresConversationStore
from app.schemas.calendar import CalendarEvent, TimeInterval
from app.schemas.patient import DemoAppointment, DemoPatientSession
from app.services.booking.service import BookingService
from app.services.calendars.calendar import CalendarError
from app.services.conversation import ConversationService
from scripts.eval_v1 import EvaluationCalendar
from scripts.try_chat_booking import ScriptedSDK, decision

DAY = "2026-12-09"
ORIGINAL = TimeInterval(start=f"{DAY}T10:00:00-03:00", end=f"{DAY}T10:45:00-03:00")
TARGET = TimeInterval(start=f"{DAY}T15:00:00-03:00", end=f"{DAY}T15:45:00-03:00")

MESSAGES = {
    "en": {
        "book": "I'd like a cleaning with Dr. Ana Souza on December 9, 2026 at 10:00.",
        "select": "The first option, please.",
        "confirm_booking": "Yes, I confirm the appointment in that summary.",
        "request_move": "Move {reference} to December 9, 2026 at 15:00.",
        "confirm_move": "Yes, I confirm moving it to the new time in that summary.",
        "check_move": "Check the status of the reschedule for {reference}.",
        "request_cancel": "Please cancel my current demo booking {reference}.",
        "confirm_cancel": "Yes, I confirm cancelling the booking in that summary.",
    },
    "pt": {
        "book": "Quero uma limpeza com a Dra. Ana Souza em 9 de dezembro de 2026 às 10h.",
        "select": "A primeira opção, por favor.",
        "confirm_booking": "Sim, confirmo o agendamento do resumo.",
        "request_move": "Reagende {reference} para 9 de dezembro de 2026 às 15h.",
        "confirm_move": "Sim, confirmo o reagendamento para o novo horário do resumo.",
        "check_move": "Consulte a situação do reagendamento de {reference}.",
        "request_cancel": "Quero cancelar meu agendamento de demonstração atual {reference}.",
        "confirm_cancel": "Sim, confirmo o cancelamento do agendamento do resumo.",
    },
}

EXPECTED = {
    "en": {
        "booked": "Booking confirmed and verified",
        "ownership": "I couldn't find that booking in your profile.",
        "move_summary": "Do you confirm moving this demo booking?",
        "pending": "The new time is still being verified",
        "moved": "Reschedule verified.",
        "cancel_summary": "Do you confirm cancelling this demo booking?",
        "cancelled": "Cancellation verified.",
    },
    "pt": {
        "booked": "Agendamento confirmado e verificado",
        "ownership": "Não encontrei essa consulta no seu perfil.",
        "move_summary": "Você confirma o reagendamento desta consulta de demonstração?",
        "pending": "O novo horário ainda está em verificação",
        "moved": "Reagendamento verificado.",
        "cancel_summary": "Você confirma o cancelamento deste agendamento de demonstração?",
        "cancelled": "Cancelamento verificado.",
    },
}


class RecoveryCalendar(EvaluationCalendar):
    """Retain calendar events across app restarts and lose the first read after a move."""

    def __init__(self, dentists: list[str]):
        super().__init__({dentist: [] for dentist in dentists})
        self.move_calls = 0
        self.missed_read_back: UUID | None = None

    def reschedule_event(self, expected: CalendarEvent, target: TimeInterval) -> None:
        self.move_calls += 1
        super().reschedule_event(expected, target)
        self.missed_read_back = expected.operation_id

    def get_event(self, *, dentist_id: str, operation_id: UUID) -> CalendarEvent | None:
        if self.missed_read_back == operation_id:
            self.missed_read_back = None
            raise CalendarError("Simulated loss of a calendar read-back")
        return super().get_event(dentist_id=dentist_id, operation_id=operation_id)


def scripted_model(language: ResponseLanguage) -> ClaudeClient:
    messages = MESSAGES[language]

    def interpret(request):
        state = json.loads(request["system"].rsplit("\n", 1)[1])["current_workflow_state"]
        message = request["messages"][-1]["content"]
        if message == messages["book"]:
            return decision(
                language=language,
                service_update={"action": "set", "service_id": "cleaning"},
                dentist_update={"action": "set", "dentist_id": "ana"},
                date_update={"action": "set", "date_range": {"start_date": DAY, "end_date": DAY}},
                time_update={
                    "action": "set",
                    "preference": {"kind": "window", "start_time": "10:00", "end_time": "10:00"},
                },
            )
        if message == messages["select"]:
            return decision(language=language, slot_update={"action": "set", "option_number": 1})
        if message == messages["confirm_booking"]:
            return decision(
                language=language,
                confirmation_update={
                    "action": "confirm",
                    "proposal_id": state["booking_proposal"]["proposal_id"],
                },
            )
        for step, action in (("request_move", "request"), ("check_move", "status")):
            prefix, suffix = messages[step].split("{reference}")
            if message.startswith(prefix) and message.endswith(suffix):
                reference = message.removeprefix(prefix).removesuffix(suffix)
                update = {"action": action, "booking_reference": reference}
                if action == "request":
                    update.update(day=DAY, start="15:00")
                return decision(language=language, intent="other", reschedule_update=update)
        if message == messages["confirm_move"]:
            return decision(
                language=language,
                intent="other",
                reschedule_update={
                    "action": "confirm",
                    "proposal_id": state["reschedule_proposal"]["proposal_id"],
                },
            )
        if message == messages["confirm_cancel"]:
            return decision(
                language=language,
                intent="other",
                cancellation_update={
                    "action": "confirm",
                    "reference_id": state["cancellation_proposal"]["proposal_id"],
                },
            )
        if message.startswith(messages["request_cancel"].split("{reference}")[0]):
            return decision(
                language=language,
                intent="other",
                cancellation_update={
                    "action": "request",
                    "reference_id": state["booking_operation"]["operation_id"],
                },
            )
        raise AssertionError("Unexpected scripted turn")

    return ClaudeClient(ScriptedSDK(interpret), model="scripted-v3", effort="low", max_tokens=1000)


@contextmanager
def isolated_schema(dsn: str) -> Iterator[str]:
    schema = f"dentist_eval_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield make_conninfo(dsn, options=f"-c search_path={schema}")
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@contextmanager
def local_app(dsn: str, llm: LLMClient, calendar: RecoveryCalendar) -> Iterator[None]:
    clinic = load_clinic_config()
    now = datetime(2026, 12, 7, 9, tzinfo=ZoneInfo(clinic.timezone))

    def clock() -> datetime:
        return now

    settings = Settings(
        _env_file=None,
        conversation_database_url=dsn,
        google_calendar_test_calendars={},
        google_calendar_client_id="",
        google_calendar_client_secret=None,
    )
    with (
        patch.object(api, "Settings", return_value=settings),
        patch.object(api, "build_claude_client", return_value=llm),
        patch.object(api, "MockCalendarService", return_value=calendar),
        patch.object(api, "ConversationService", partial(ConversationService, clock=clock)),
        patch.object(api, "BookingService", partial(BookingService, clock=clock)),
    ):
        yield


def create_profile(client: TestClient, name: str) -> DemoPatientSession:
    response = client.post("/demo-patients", json={"display_name": name})
    response.raise_for_status()
    return DemoPatientSession.model_validate(response.json())


def appointments(client: TestClient, profile: DemoPatientSession) -> list[DemoAppointment]:
    response = client.get(
        "/demo-patients/appointments", headers={"X-Patient-Session": profile.session_token}
    )
    response.raise_for_status()
    return [DemoAppointment.model_validate(row) for row in response.json()]


def run_case(dsn: str, language: ResponseLanguage, llm: LLMClient) -> None:
    calendar = RecoveryCalendar([dentist.id for dentist in load_clinic_config().dentists])
    expected = EXPECTED[language]
    store = PostgresConversationStore(dsn)
    reference = ""

    def chat(client, profile, conversation, step, *, expect=None):
        response = client.post(
            "/chat",
            headers={"X-Patient-Session": profile.session_token},
            json={
                "conversation_id": conversation,
                "message": MESSAGES[language][step].format(reference=reference),
            },
        )
        response.raise_for_status()
        reply = response.json()["reply"]
        if expect is not None:
            assert expected[expect] in reply, (
                f"{step} did not produce the expected {language} reply"
            )
        return reply

    def patient_row(client, *, status, interval):
        [row] = appointments(client, owner)
        assert row.status == status and (row.starts_at, row.ends_at) == (
            interval.start,
            interval.end,
        )
        assert row.reference == reference and (row.dentist_id, row.service_id) == (
            "ana",
            "cleaning",
        )

    with local_app(dsn, llm, calendar):
        with TestClient(api.app, client=("127.0.0.1", 50000)) as client:
            owner = create_profile(client, "Fictional V3 patient")
            other = create_profile(client, "Fictional second patient")
            chat(client, owner, "booking", "book")
            chat(client, owner, "booking", "select")
            assert calendar.create_calls == 0 and appointments(client, owner) == []

        with TestClient(api.app, client=("127.0.0.1", 50000)) as client:
            profile = client.get(
                "/demo-patients/me", headers={"X-Patient-Session": owner.session_token}
            )
            profile.raise_for_status()
            assert UUID(profile.json()["patient_id"]) == owner.patient_id
            reply = chat(client, owner, "booking", "confirm_booking", expect="booked")
            [booked] = store.patient_appointments(owner.patient_id)
            reference = booked.reference
            assert reference in reply and calendar.create_calls == 1
            patient_row(client, status="verified", interval=ORIGINAL)
            initial_event = calendar.get_event(dentist_id="ana", operation_id=booked.operation_id)
            assert initial_event is not None and initial_event.interval == ORIGINAL
            assert initial_event.event_id == booked.event_id
            print(f"{language}: restart and booking confirmation passed", flush=True)

            assert appointments(client, other) == []
            chat(client, other, "booking", "request_move", expect="ownership")
            assert calendar.move_calls == 0
            summary = chat(client, owner, "reschedule", "request_move", expect="move_summary")
            assert reference in summary and "10:00:00" in summary and "15:00:00" in summary
            assert calendar.move_calls == 0
            chat(client, owner, "reschedule", "confirm_move", expect="pending")
            patient_row(client, status="rescheduling_pending", interval=ORIGINAL)
            assert calendar.move_calls == 1
            moved_event = calendar.get_event(dentist_id="ana", operation_id=booked.operation_id)
            assert moved_event == initial_event.model_copy(update={"interval": TARGET})
            assert calendar.get_busy_intervals("ana", ORIGINAL) == []
            assert calendar.get_busy_intervals("ana", TARGET) == [TARGET]
            print(f"{language}: ownership, exact approval, and uncertain move passed", flush=True)

        with TestClient(api.app, client=("127.0.0.1", 50000)) as client:
            reply = chat(client, owner, "after-restart", "check_move", expect="moved")
            assert reference in reply and calendar.move_calls == 1
            patient_row(client, status="verified", interval=TARGET)
            [moved] = store.patient_appointments(owner.patient_id)
            assert moved.pending_reschedule is None and moved.event_id == booked.event_id
            assert moved.operation_id == booked.operation_id
            print(
                f"{language}: verified the same move after restart with one calendar update",
                flush=True,
            )

            summary = chat(client, owner, "booking", "request_cancel", expect="cancel_summary")
            assert reference in summary and "15:00:00" in summary and calendar.cancel_calls == 0
            chat(client, owner, "booking", "confirm_cancel", expect="cancelled")
            patient_row(client, status="cancelled", interval=TARGET)
            assert calendar.is_event_cancelled(moved_event)
            assert calendar.get_busy_intervals("ana", TARGET) == []
            assert calendar.snapshot() == {"create_calls": 1, "cancel_calls": 1, "active_events": 0}
            assert calendar.move_calls == 1
            print(f"{language}: cancellation of the moved event passed", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-model", action="store_true", help="Use paid Claude calls")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without Python optimization so the workflow assertions execute")
    if not (dsn := os.environ.get("TEST_CONVERSATION_DATABASE_URL")):
        parser.error("Set TEST_CONVERSATION_DATABASE_URL to a PostgreSQL test database")

    live_model = build_claude_client(Settings()) if args.live_model else None
    passed = 0
    for language in ("en", "pt"):
        try:
            with isolated_schema(dsn) as case_dsn:
                run_case(case_dsn, language, live_model or scripted_model(language))
        except AssertionError as exc:
            print(f"{language}: failed ({str(exc) or 'workflow assertion'})")
        except psycopg.Error:
            print(f"{language}: PostgreSQL failure")
        except Exception as exc:
            print(f"{language}: failed ({type(exc).__name__})")
        else:
            passed += 1
    mode = "live Claude" if args.live_model else "scripted Claude"
    print(f"{passed}/2 durable patient workflow cases passed ({mode})")
    return int(passed != 2)


if __name__ == "__main__":
    raise SystemExit(main())
