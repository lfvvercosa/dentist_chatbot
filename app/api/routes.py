"""HTTP layer: validate input, authorize the selected demo mode, and call the service."""

import logging
from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.google_calendar import require_local_google_calendar
from app.llm.client import LLMError
from app.persistence.conversations import ConversationStorageError
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.calendars.calendar import CalendarError
from app.services.calendars.google_setup import CalendarSetupError
from app.services.conversation import ConversationService

router = APIRouter()
logger = logging.getLogger(__name__)


def get_conversation_service(request: Request) -> ConversationService:
    """Returns the service built at startup (app/main.py). Tests swap it via
    app.dependency_overrides."""
    return request.app.state.conversation_service


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.post("/chat")
def chat(
    request: ChatRequest,
    http_request: Request,
    service: Annotated[ConversationService, Depends(get_conversation_service)],
) -> ChatResponse:
    setup = getattr(http_request.app.state, "google_calendar_setup", None)
    try:
        if setup is not None and setup.booking_enabled:
            require_local_google_calendar(http_request)
            session_id = http_request.headers.get("X-Calendar-Session", "")
            # Namespace live history without sending the session credential through chat logging.
            key = sha256(f"{session_id}:{request.conversation_id}".encode()).hexdigest()
            with setup.booking_chat(session_id):
                reply = service.handle_message(key, request.message)
        else:
            reply = service.handle_message(request.conversation_id, request.message)
    except CalendarSetupError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except CalendarError as exc:
        raise HTTPException(502, detail=str(exc)) from exc
    except ConversationStorageError as exc:
        logger.warning("chat outcome=error reason=conversation_storage")
        raise HTTPException(
            status_code=503, detail="Conversation storage is temporarily unavailable. Try again."
        ) from exc
    except LLMError as exc:
        # Our problem, not the client's: 503 says "try again later". The details are
        # already logged by the service and are not sent to the client.
        raise HTTPException(
            status_code=503, detail="The assistant is temporarily unavailable. Please try again."
        ) from exc
    return ChatResponse(conversation_id=request.conversation_id, reply=reply)
