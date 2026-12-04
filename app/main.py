"""FastAPI application. Run with: uv run uvicorn app.main:app --reload"""

import logging
from contextlib import ExitStack, asynccontextmanager

import httpx2
from fastapi import FastAPI

from app.api.google_calendar import router as google_calendar_router
from app.api.patients import router as patient_router
from app.api.routes import router
from app.core.clinic_config import load_clinic_config
from app.core.scheduling_config import load_scheduling_config
from app.core.settings import Settings
from app.llm.claude import build_claude_client
from app.persistence.conversations import open_postgres_persistence
from app.persistence.patients import PostgresPatientStore
from app.prompts.system_prompt import build_system_prompt
from app.services.booking.service import BookingService
from app.services.calendars.calendar import MockCalendarService
from app.services.calendars.google_client import GoogleCalendarService
from app.services.calendars.google_setup import GoogleCalendarSetup
from app.services.conversation import ConversationService
from app.services.escalation import EscalationService
from app.services.scheduling.availability import AvailabilityService

# uvicorn configures only its own loggers; without this, our INFO lines are dropped.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# Google event request paths contain calendar and event IDs.
logging.getLogger("httpx2").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once, before the first request. A broken clinic.yaml raises here,
    # so the server refuses to start instead of answering with wrong facts.
    settings = Settings()
    config = load_clinic_config()
    system_prompt = build_system_prompt(config)
    scheduling = load_scheduling_config()
    test_calendars = settings.google_calendar_test_calendars
    client_id = settings.google_calendar_client_id
    client_secret = settings.google_calendar_client_secret
    if test_calendars and not (client_id and client_secret):
        raise ValueError(
            "Google test booking requires the local Google OAuth client ID and secret."
        )
    with ExitStack() as resources:
        store, checkpointer = None, None
        app.state.demo_patients = None
        if database_url := settings.conversation_database_url:
            dsn = database_url.get_secret_value()
            store, checkpointer = resources.enter_context(open_postgres_persistence(dsn))
            app.state.demo_patients = PostgresPatientStore(dsn)
        setup = None
        calendar = MockCalendarService({dentist.id: [] for dentist in config.dentists})
        if client_id and client_secret:
            http = resources.enter_context(httpx2.Client(timeout=10))
            setup = GoogleCalendarSetup(
                config,
                scheduling,
                http,
                client_id=client_id,
                client_secret=client_secret.get_secret_value(),
                redirect_uri=settings.google_calendar_redirect_uri,
                test_calendars=test_calendars,
                refresh_token_file=settings.google_calendar_refresh_token_file
                if test_calendars
                else None,
            )
            if setup.booking_enabled:
                calendar = GoogleCalendarService(
                    http, access_token=setup.booking_token, test_calendars=test_calendars
                )
        app.state.google_calendar_setup = setup
        app.state.calendar_service = calendar
        app.state.availability_service = AvailabilityService(config, calendar, scheduling)
        app.state.booking_service = BookingService(config, calendar, scheduling)
        app.state.conversation_service = ConversationService(
            build_claude_client(settings),
            system_prompt,
            EscalationService(config.emergency),
            config,
            availability=app.state.availability_service,
            booking=app.state.booking_service,
            calendar_mode="google_test" if test_calendars else "mock",
            store=store,
            checkpointer=checkpointer,
        )
        yield


app = FastAPI(title="Big Smile Clinic Assistant API", version="3.0.0.dev0", lifespan=lifespan)
app.include_router(router)
app.include_router(google_calendar_router)
app.include_router(patient_router)
