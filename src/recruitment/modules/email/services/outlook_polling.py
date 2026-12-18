"""Poll delegated Outlook inboxes through the existing durable email queue."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.email.adapters.composio import mailer
from recruitment.modules.email.adapters.outlook import cursor_path, initial_cursor

POLL_SECONDS = 60


def schedule(database: SharedDatabase) -> None:
    bucket = int(datetime.now(UTC).timestamp()) // POLL_SECONDS
    with database.transaction() as connection:
        rows = connection.execute(
            """SELECT m.tenant_id,m.id FROM frontdesk.mailbox_connections m
               WHERE m.provider='outlook' AND m.status='active'
                 AND m.provider_sync_cursor IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM frontdesk.workflow_jobs j
                     WHERE j.tenant_id=m.tenant_id AND j.job_type='process_email'
                       AND j.status IN ('queued','leased') AND j.payload->>'mailbox'=m.id::text
                       AND j.payload->>'action'='poll_outlook')"""
        ).fetchall()
        for row in rows:
            enqueue(
                connection,
                row["tenant_id"],
                "process_email",
                f"outlook-poll:{row['id']}:{bucket}",
                {"action": "poll_outlook", "mailbox": str(row["id"])},
            )


def sync(database: SharedDatabase, settings: Settings, tenant: UUID, mailbox: UUID) -> None:
    with database.transaction() as connection:
        account = connection.execute(
            """SELECT * FROM frontdesk.mailbox_connections WHERE tenant_id=%s AND id=%s
               AND provider='outlook' AND status='active' AND provider_sync_cursor IS NOT NULL""",
            (tenant, mailbox),
        ).fetchone()
    if not account or settings.composio_mode != "live":
        return
    cursor = account["provider_sync_cursor"]
    try:
        data = mailer(settings).outlook(account, "GET", cursor)
    except AppError as error:
        with database.transaction() as connection:
            if error.code == "MAILBOX_RECONNECT":
                connection.execute(
                    """UPDATE frontdesk.mailbox_connections SET status='reconnect_required'
                       WHERE tenant_id=%s AND id=%s AND composio_connected_account_id=%s""",
                    (tenant, mailbox, account["composio_connected_account_id"]),
                )
                return
            if error.code == "OUTLOOK_SYNC_EXPIRED":
                since = account["last_synced_at"] or account["verified_at"]
                reset = initial_cursor(account["mailbox_address"], since - timedelta(minutes=5))
                connection.execute(
                    """UPDATE frontdesk.mailbox_connections SET provider_sync_cursor=%s
                       WHERE tenant_id=%s AND id=%s AND provider_sync_cursor=%s""",
                    (reset, tenant, mailbox, cursor),
                )
                return
        raise
    link = data.get("@odata.nextLink") or data.get("@odata.deltaLink")
    if not isinstance(link, str) or not isinstance(data.get("value"), list):
        raise ProviderError("OUTLOOK_SYNC_RESPONSE", retryable=True)
    next_cursor = cursor_path(link)
    with database.transaction() as connection:
        lock(connection, f"phase2-tenant:{tenant}")
        updated = connection.execute(
            """UPDATE frontdesk.mailbox_connections SET provider_sync_cursor=%s,last_synced_at=now()
               WHERE tenant_id=%s AND id=%s AND status='active' AND provider_sync_cursor=%s
                 AND composio_connected_account_id=%s""",
            (next_cursor, tenant, mailbox, cursor, account["composio_connected_account_id"]),
        )
        if not updated.rowcount:
            return
        for item in data["value"]:
            identifier = (
                item.get("id") if isinstance(item, dict) and "@removed" not in item else None
            )
            if isinstance(identifier, str):
                enqueue(
                    connection,
                    tenant,
                    "process_email",
                    f"outlook:{mailbox}:{identifier}",
                    {
                        "action": "record_screening_reply",
                        "mailbox": str(mailbox),
                        "provider_message": identifier,
                    },
                )
