"""Store calendar operations as typed PostgreSQL appointment rows."""

from uuid import UUID

from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb

from app.schemas.appointment import AppointmentSlot, BookingProposal
from app.schemas.booking import BookingOperation, RescheduleProposal
from app.schemas.calendar import TimeInterval

CREATE_APPOINTMENTS = """
    CREATE TABLE IF NOT EXISTS appointments (
        operation_id uuid PRIMARY KEY,
        conversation_id text NOT NULL REFERENCES dentist_conversations (conversation_id),
        proposal_id uuid NOT NULL UNIQUE,
        dentist_id text NOT NULL,
        service_id text NOT NULL,
        starts_at timestamptz NOT NULL,
        ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
        calendar_event_id text CHECK (calendar_event_id <> ''),
        status text NOT NULL CHECK (status IN ('in_progress', 'verified', 'failed', 'unknown')),
        cancellation_status text NOT NULL CHECK (
            cancellation_status IN ('none', 'unknown', 'cancelled')
        ),
        CHECK (status <> 'verified' OR calendar_event_id IS NOT NULL),
        CHECK (cancellation_status = 'none' OR status = 'verified')
    )
"""

_BOOKING_ORDER = ("in_progress", "failed", "unknown", "verified")
_CANCELLATION_ORDER = ("none", "unknown", "cancelled")


class AppointmentStorageError(Exception):
    """The stored appointment cannot be safely loaded or updated."""


def load_appointments(
    conn: Connection, ids: list[UUID], patient_id: UUID | None
) -> dict[UUID, BookingOperation]:
    if not ids:
        return {}
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT * FROM appointments WHERE operation_id = ANY(%s)
                AND patient_id IS NOT DISTINCT FROM %s
            """,
            (ids, patient_id),
        ).fetchall()
    if len(rows) != len(set(ids)):
        raise AppointmentStorageError("A conversation references a missing appointment")
    return {row["operation_id"]: _operation_from_row(row) for row in rows}


def list_patient_appointments(conn: Connection, patient_id: UUID) -> list[BookingOperation]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT * FROM appointments WHERE patient_id = %s AND status = 'verified'
            ORDER BY starts_at, operation_id
            """,
            (patient_id,),
        ).fetchall()
    return [_operation_from_row(row) for row in rows]


def save_appointment(
    conn: Connection,
    conversation_id: str,
    operation: BookingOperation,
    previous: BookingOperation | None = None,
    *,
    migrating: bool = False,
    patient_id: UUID | None = None,
) -> None:
    if previous is not None:
        _update_appointment(conn, previous, operation)
        return

    slot = operation.proposal.slot
    inserted = conn.execute(
        """
        INSERT INTO appointments (
            operation_id, conversation_id, proposal_id, dentist_id, service_id,
            starts_at, ends_at, calendar_event_id, status, cancellation_status, patient_id,
            pending_reschedule
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (operation_id) DO NOTHING
        """,
        (
            operation.operation_id,
            conversation_id,
            operation.proposal.proposal_id,
            slot.dentist_id,
            slot.service_id,
            slot.interval.start,
            slot.interval.end,
            operation.event_id,
            operation.status,
            operation.cancellation_status,
            patient_id,
            _pending_reschedule(operation),
        ),
    )
    if inserted.rowcount == 1:
        return
    if not migrating and operation.status != "verified":
        raise AppointmentStorageError("A booking attempt already exists for this operation ID")

    # Calendar lookup and older snapshots can reference one appointment from different chats.
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT * FROM appointments WHERE operation_id = %s FOR UPDATE",
            (operation.operation_id,),
        ).fetchone()
    if row is None or row["patient_id"] != patient_id:
        raise AppointmentStorageError("Appointment is unavailable to this conversation")
    existing = _operation_from_row(row)
    if existing.proposal.slot != slot:
        raise AppointmentStorageError("Appointment slot conflicts with the stored operation")
    status = max(existing.status, operation.status, key=_BOOKING_ORDER.index)
    cancellation = existing.cancellation_status
    if migrating:
        cancellation = max(
            cancellation, operation.cancellation_status, key=_CANCELLATION_ORDER.index
        )
    merged = existing.model_copy(
        update={
            "status": status,
            "event_id": operation.event_id or existing.event_id,
            "cancellation_status": cancellation,
        }
    )
    if merged != existing:
        _update_appointment(conn, existing, merged)


def _operation_from_row(row: DictRow) -> BookingOperation:
    return BookingOperation(
        operation_id=row["operation_id"],
        proposal=BookingProposal(
            proposal_id=row["proposal_id"],
            slot=AppointmentSlot(
                dentist_id=row["dentist_id"],
                service_id=row["service_id"],
                interval=TimeInterval(start=row["starts_at"], end=row["ends_at"]),
            ),
        ),
        event_id=row["calendar_event_id"],
        status=row["status"],
        cancellation_status=row["cancellation_status"],
        pending_reschedule=row["pending_reschedule"],
    )


def _pending_reschedule(operation: BookingOperation) -> Jsonb | None:
    pending = operation.pending_reschedule
    return Jsonb(pending.model_dump(mode="json")) if pending is not None else None


def _update_appointment(
    conn: Connection, previous: BookingOperation, operation: BookingOperation
) -> None:
    if previous.event_id is not None and previous.event_id != operation.event_id:
        raise AppointmentStorageError("Cannot change the bound calendar event")
    pending: RescheduleProposal | None = previous.pending_reschedule
    if previous.proposal != operation.proposal:
        if (
            pending is None
            or operation.pending_reschedule is not None
            or operation.proposal.proposal_id != pending.proposal_id
            or operation.proposal.slot != pending.target
        ):
            raise AppointmentStorageError("Cannot change the appointment without a saved move")
    elif pending is not None and operation.pending_reschedule not in (None, pending):
        raise AppointmentStorageError("Cannot replace an unverified move")
    interval = operation.proposal.slot.interval
    updated = conn.execute(
        """
        UPDATE appointments
        SET status = %s, cancellation_status = %s, calendar_event_id = %s,
            proposal_id = %s, starts_at = %s, ends_at = %s, pending_reschedule = %s
        WHERE operation_id = %s AND status = %s AND cancellation_status = %s
            AND calendar_event_id IS NOT DISTINCT FROM %s
            AND proposal_id = %s AND pending_reschedule IS NOT DISTINCT FROM %s
        """,
        (
            operation.status,
            operation.cancellation_status,
            operation.event_id,
            operation.proposal.proposal_id,
            interval.start,
            interval.end,
            _pending_reschedule(operation),
            operation.operation_id,
            previous.status,
            previous.cancellation_status,
            previous.event_id,
            previous.proposal.proposal_id,
            _pending_reschedule(previous),
        ),
    )
    if updated.rowcount != 1:
        raise AppointmentStorageError("Appointment changed during the turn")
