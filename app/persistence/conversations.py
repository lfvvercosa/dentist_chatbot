"""PostgreSQL conversation snapshots and LangGraph checkpoint setup."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from uuid import UUID

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import ValidationError

from app.persistence.appointments import (
    CREATE_APPOINTMENTS,
    AppointmentStorageError,
    load_appointments,
    save_appointment,
)
from app.schemas.booking import BookingOperation
from app.schemas.conversation import ConversationStage, ConversationState

_BOOKING_FIELDS = {"booking_operation", "completed_bookings"}
_CANCELLATION_STAGES: dict[str, ConversationStage] = {
    "none": "booked",
    "unknown": "cancellation_unknown",
    "cancelled": "cancelled",
}


class ConversationStorageError(Exception):
    """Conversation state or its graph checkpoint could not be loaded or saved."""


class PostgresConversationStore:
    def __init__(self, dsn: str):
        self._dsn = dsn

    @contextmanager
    def turn(
        self, conversation_id: str
    ) -> Generator[tuple[ConversationState, Callable[[], None]], None, None]:
        try:
            with psycopg.connect(self._dsn, autocommit=True) as conn:
                # The session lock spans the turn without holding a transaction open during Claude
                # or calendar calls. Closing the connection releases it even when the turn fails.
                conn.execute(
                    "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                    (f"dentist-chatbot:conversation:{conversation_id}",),
                )
                row = conn.execute(
                    "SELECT state FROM dentist_conversations WHERE conversation_id = %s",
                    (conversation_id,),
                ).fetchone()
                try:
                    state = _restore_state(conn, row[0]) if row else ConversationState()
                except (ValidationError, AppointmentStorageError, ValueError, TypeError):
                    raise ConversationStorageError(
                        "Could not read saved conversation state"
                    ) from None

                saved_operations = _booking_operations(state)

                def save() -> None:
                    nonlocal saved_operations
                    operations = _booking_operations(state)
                    try:
                        with conn.transaction():
                            conn.execute(
                                """
                                INSERT INTO dentist_conversations (conversation_id, state)
                                VALUES (%s, %s)
                                ON CONFLICT (conversation_id) DO UPDATE SET state = EXCLUDED.state
                                """,
                                (conversation_id, Jsonb(_snapshot(state))),
                            )
                            # Take shared appointment row locks in a consistent order.
                            for operation_id in sorted(operations):
                                operation = operations[operation_id]
                                previous = saved_operations.get(operation_id)
                                if operation != previous:
                                    save_appointment(conn, conversation_id, operation, previous)
                    except (psycopg.Error, ValidationError, AppointmentStorageError):
                        raise ConversationStorageError(
                            "Could not save conversation state"
                        ) from None
                    saved_operations = operations

                yield state, save
        except psycopg.Error:
            raise ConversationStorageError("Could not access conversation storage") from None


def _booking_operations(state: ConversationState) -> dict[UUID, BookingOperation]:
    operations = {operation.operation_id: operation for operation in state.completed_bookings}
    if state.booking_operation is not None:
        operations[state.booking_operation.operation_id] = state.booking_operation
    return operations


def _snapshot(state: ConversationState) -> dict:
    snapshot = state.model_dump(mode="json", exclude=_BOOKING_FIELDS)
    current = state.booking_operation
    snapshot["booking_operation_id"] = str(current.operation_id) if current is not None else None
    snapshot["completed_booking_ids"] = [
        str(operation.operation_id) for operation in state.completed_bookings
    ]
    return snapshot


def _restore_state(conn: psycopg.Connection, snapshot: dict) -> ConversationState:
    if _BOOKING_FIELDS.intersection(snapshot):
        raise AppointmentStorageError("Conversation still has embedded booking records")
    current_id = snapshot.pop("booking_operation_id", None)
    completed_ids = [UUID(item) for item in snapshot.pop("completed_booking_ids", [])]
    current = UUID(current_id) if current_id is not None else None
    ids = completed_ids if current is None else [current, *completed_ids]
    operations = load_appointments(conn, ids)
    state = ConversationState.model_validate(
        {
            **snapshot,
            "booking_operation": operations.get(current),
            "completed_bookings": [operations[item] for item in completed_ids],
        }
    )
    operation = state.booking_operation
    if (
        operation is not None
        and operation.status == "verified"
        and (state.stage in _CANCELLATION_STAGES.values())
    ):
        state.stage = _CANCELLATION_STAGES[operation.cancellation_status]
    return state


def _migrate_embedded_bookings(conn: psycopg.Connection) -> None:
    rows = conn.execute(
        """
        SELECT conversation_id, state FROM dentist_conversations
        WHERE state ? 'booking_operation' OR state ? 'completed_bookings'
        ORDER BY (jsonb_typeof(state->'booking_operation') = 'object') DESC NULLS LAST,
            conversation_id
        FOR UPDATE
        """
    )
    for row in rows:
        conversation_id = row["conversation_id"]
        state = ConversationState.model_validate(row["state"])
        for operation in _booking_operations(state).values():
            save_appointment(conn, conversation_id, operation, migrating=True)
        conn.execute(
            "UPDATE dentist_conversations SET state = %s WHERE conversation_id = %s",
            (Jsonb(_snapshot(state)), conversation_id),
        )


@contextmanager
def open_postgres_persistence(
    dsn: str,
) -> Generator[tuple[PostgresConversationStore, PostgresSaver], None, None]:
    options = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
    with psycopg.connect(dsn, **options) as conn:
        conn.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
            ("dentist-chatbot:schema",),
        )
        with conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dentist_conversations (
                    conversation_id text PRIMARY KEY,
                    state jsonb NOT NULL
                )
                """
            )
            conn.execute(CREATE_APPOINTMENTS)
            _migrate_embedded_bookings(conn)
        PostgresSaver(conn).setup()
    # PostgresSaver serializes its own queries. A pool can replace a broken connection.
    with ConnectionPool(dsn, min_size=1, max_size=1, kwargs=options, open=False) as pool:
        yield PostgresConversationStore(dsn), PostgresSaver(pool)
