"""Withdraw call consent after a screening and erase what the calls captured."""

from uuid import UUID, uuid4

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.screening.services.booking_tokens import (
    invalid_token,
    token_hash,
    validate_token,
)
from recruitment.modules.screening.services.outreach import secret


def erase_call_data(connection: Connection, tenant: UUID, screening: UUID) -> None:
    """Record the withdrawal and erase transcripts, traces, quotes and recordings.

    The recording rows are marked deleted here; the scheduler's file sweep removes the WAV files,
    because only it mounts the recordings volume writable.
    """
    if connection.execute(
        """SELECT 1 FROM frontdesk.call_attempts WHERE tenant_id=%s AND screening_id=%s
           AND status IN ('dial_unknown','ringing','active')""",
        (tenant, screening),
    ).fetchone():
        raise AppError("ACTIVE_CALL", "Wait for the current call to finish first.", 409)
    connection.execute(
        """UPDATE frontdesk.screening_bookings SET consent_withdrawn_at=now()
           WHERE tenant_id=%s AND screening_id=%s AND consent_accepted_at IS NOT NULL
             AND consent_withdrawn_at IS NULL""",
        (tenant, screening),
    )
    connection.execute(
        """UPDATE frontdesk.screening_bookings SET status='cancelled',cancelled_at=now()
           WHERE tenant_id=%s AND screening_id=%s AND status='booked'""",
        (tenant, screening),
    )
    connection.execute(
        """UPDATE frontdesk.call_attempts SET status='cancelled'
           WHERE tenant_id=%s AND screening_id=%s AND status='queued'""",
        (tenant, screening),
    )
    erase_captures(connection, tenant, screening)


def erase_captures(connection: Connection, tenant: UUID, screening: UUID) -> None:
    """Delete transcripts and call traces, empty answer quotes and mark recordings deleted."""
    connection.execute(
        """DELETE FROM frontdesk.call_transcript_turns t USING frontdesk.call_attempts a
           WHERE (t.tenant_id,t.attempt_id)=(a.tenant_id,a.id)
             AND a.tenant_id=%s AND a.screening_id=%s""",
        (tenant, screening),
    )
    connection.execute(
        """UPDATE frontdesk.screening_items SET evidence='[]'
           WHERE tenant_id=%s AND screening_id=%s AND evidence<>'[]'""",
        (tenant, screening),
    )
    connection.execute(
        """UPDATE frontdesk.assets f SET deleted_at=now(),
                  metadata=f.metadata || '{"status":"deleted"}'
           FROM frontdesk.call_attempts a
           WHERE (f.tenant_id,f.id)=(a.tenant_id,a.recording_asset_id)
             AND a.tenant_id=%s AND a.screening_id=%s AND f.deleted_at IS NULL""",
        (tenant, screening),
    )
    connection.execute(
        """UPDATE frontdesk.call_attempts SET trace='{}'
           WHERE tenant_id=%s AND screening_id=%s AND trace<>'{}'""",
        (tenant, screening),
    )


def withdraw_by_candidate(database: SharedDatabase, settings: Settings, token: str) -> Row:
    """Let the candidate withdraw with their booking link, also once the call has happened."""
    screening = validate_token(secret(settings), token)
    with database.transaction() as connection:
        row = connection.execute(
            """SELECT tenant_id,application_id FROM frontdesk.screenings
               WHERE id=%s AND booking_token_hash=%s""",
            (screening, token_hash(token)),
        ).fetchone()
        if not row:
            raise invalid_token()
        lock(connection, f"phase2-tenant:{row['tenant_id']}")
        erase_call_data(connection, row["tenant_id"], screening)
        connection.execute(
            """INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id,screening_id)
               VALUES (%s,'Candidate withdrew call consent · recording deleted',%s,%s)""",
            (row["tenant_id"], row["application_id"], screening),
        )
    return {"status": "consent_withdrawn"}


def consent_state(database: SharedDatabase, settings: Settings, token: str) -> Row:
    """Tell the booking page whether call consent can still be withdrawn, and nothing more."""
    screening = validate_token(secret(settings), token)
    with database.transaction() as connection:
        row = connection.execute(
            """SELECT bool_or(b.consent_accepted_at IS NOT NULL
                              AND b.consent_withdrawn_at IS NULL) AS given,
                      bool_or(b.consent_withdrawn_at IS NOT NULL) AS withdrawn
               FROM frontdesk.screenings s
               LEFT JOIN frontdesk.screening_bookings b
                 ON (b.tenant_id,b.screening_id)=(s.tenant_id,s.id)
               WHERE s.id=%s AND s.booking_token_hash=%s GROUP BY s.id""",
            (screening, token_hash(token)),
        ).fetchone()
    if not row:
        raise invalid_token()
    return {"consent": "given" if row["given"] else "withdrawn" if row["withdrawn"] else "none"}


def withdraw_by_hr(database: SharedDatabase, identity: ActorIdentity, screening: UUID) -> Row:
    """Record a withdrawal the candidate sent HR another way, such as by email or phone."""
    tenant = identity.tenant_id
    with database.transaction() as connection:
        member = ensure_member(connection, identity)
        if not connection.execute(
            "SELECT 1 FROM frontdesk.screenings WHERE tenant_id=%s AND id=%s",
            (tenant, screening),
        ).fetchone():
            raise missing()
        erase_call_data(connection, tenant, screening)
        append(
            connection,
            AuditEvent(
                uuid4(), tenant, member, "screening.consent_withdrawn", "screening", screening, {}
            ),
        )
    return {"status": "consent_withdrawn"}
