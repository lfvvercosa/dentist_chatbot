"""Store demo patient profiles and hashed session credentials."""

from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID, uuid4

import psycopg

from app.persistence.appointments import list_patient_appointments
from app.schemas.booking import BookingOperation

CREATE_PATIENTS = """
    CREATE TABLE IF NOT EXISTS patients (
        patient_id uuid PRIMARY KEY,
        display_name text NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 60),
        session_hash bytea NOT NULL UNIQUE
    )
"""


class PostgresPatientStore:
    def __init__(self, dsn: str):
        self._dsn = dsn

    def create(self, display_name: str) -> tuple[UUID, str]:
        patient_id = uuid4()
        token = token_urlsafe(32)
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                """
                INSERT INTO patients (patient_id, display_name, session_hash) VALUES (%s, %s, %s)
                """,
                (patient_id, display_name, sha256(token.encode()).digest()),
            )
        return patient_id, token

    def profiles(self) -> list[tuple[UUID, str]]:
        with psycopg.connect(self._dsn) as conn:
            return conn.execute(
                """
                SELECT patient_id, display_name FROM patients
                ORDER BY lower(display_name), display_name, patient_id
                """
            ).fetchall()

    def find_session(self, token: str) -> tuple[UUID, str] | None:
        with psycopg.connect(self._dsn) as conn:
            return conn.execute(
                "SELECT patient_id, display_name FROM patients WHERE session_hash = %s",
                (sha256(token.encode()).digest(),),
            ).fetchone()

    def appointments(self, patient_id: UUID) -> list[BookingOperation]:
        with psycopg.connect(self._dsn) as conn:
            return list_patient_appointments(conn, patient_id)
