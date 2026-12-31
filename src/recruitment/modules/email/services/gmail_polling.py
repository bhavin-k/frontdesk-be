"""Recover Gmail inbox events that did not reach the webhook."""

from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from uuid import UUID

from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.email.adapters.composio import AUTH_UNCONFIRMED, mailer
from recruitment.modules.email.services import mailbox_health
from recruitment.modules.email.services.composio_events import GMAIL_MESSAGE_ID
from recruitment.modules.email.services.outlook_polling import POLL_SECONDS

INITIAL_LOOKBACK = timedelta(minutes=10)
OVERLAP = timedelta(minutes=2)


def schedule(database: SharedDatabase) -> None:
    bucket = int(datetime.now(UTC).timestamp()) // POLL_SECONDS
    with database.transaction() as connection:
        mailboxes = connection.execute(
            """SELECT m.tenant_id,m.id FROM frontdesk.mailbox_connections m
               WHERE m.provider='gmail' AND m.status='active'
                 AND NOT starts_with(m.composio_connected_account_id,'fake:')
                 AND NOT EXISTS (SELECT 1 FROM frontdesk.workflow_jobs j
                     WHERE j.tenant_id=m.tenant_id AND j.job_type='process_email'
                       AND j.status IN ('queued','leased')
                       AND j.payload->>'mailbox'=m.id::text
                       AND j.payload->>'action'='poll_gmail')"""
        ).fetchall()
        for mailbox in mailboxes:
            enqueue(
                connection,
                mailbox["tenant_id"],
                "process_email",
                f"gmail-poll:{mailbox['id']}:{bucket}",
                {"action": "poll_gmail", "mailbox": str(mailbox["id"])},
            )


def sync(database: SharedDatabase, settings: Settings, tenant: UUID, mailbox: UUID) -> None:
    with database.transaction() as connection:
        account = connection.execute(
            """SELECT * FROM frontdesk.mailbox_connections
               WHERE tenant_id=%s AND id=%s AND provider='gmail' AND status='active'
                 AND NOT starts_with(composio_connected_account_id,'fake:')""",
            (tenant, mailbox),
        ).fetchone()
    if not account or settings.composio_mode != "live":
        return
    previous = account["last_synced_at"]
    scanned_until = datetime.now(UTC)
    since = (
        previous - OVERLAP
        if previous
        else max(account["verified_at"], scanned_until - INITIAL_LOOKBACK)
    )
    params = {
        "q": f"in:inbox after:{int(since.timestamp())} before:{int(scanned_until.timestamp())}",
        "maxResults": "100",
    }
    adapter = mailer(settings)
    messages: set[str] = set()
    try:
        while True:
            response = adapter.gmail(account, "GET", "/messages?" + urlencode(params))
            items = response.get("messages", [])
            if not isinstance(items, list):
                raise ProviderError("GMAIL_SYNC_RESPONSE", retryable=True)
            for item in items:
                identifier = item.get("id") if isinstance(item, dict) else None
                if isinstance(identifier, str) and GMAIL_MESSAGE_ID.fullmatch(identifier):
                    messages.add(identifier)
            page = response.get("nextPageToken")
            if not page:
                break
            if not isinstance(page, str) or page == params.get("pageToken"):
                raise ProviderError("GMAIL_SYNC_RESPONSE", retryable=True)
            params["pageToken"] = page
    except AppError as error:
        if error.code != "MAILBOX_RECONNECT":
            raise
        with database.transaction() as connection:
            mailbox_health.require_reconnect(
                connection, tenant, mailbox, account["composio_connected_account_id"]
            )
        return
    except ProviderError as error:
        if error.code == AUTH_UNCONFIRMED:
            mailbox_health.auth_unconfirmed(
                database, tenant, mailbox, account["composio_connected_account_id"]
            )
        raise
    with database.transaction() as connection:
        lock(connection, f"phase2-tenant:{tenant}")
        updated = connection.execute(
            """UPDATE frontdesk.mailbox_connections SET last_synced_at=%s
               WHERE tenant_id=%s AND id=%s AND status='active'
                 AND composio_connected_account_id=%s
                 AND last_synced_at IS NOT DISTINCT FROM %s""",
            (scanned_until, tenant, mailbox, account["composio_connected_account_id"], previous),
        )
        if updated.rowcount:
            mailbox_health.healthy(connection, tenant, mailbox)
            for message in sorted(messages):
                enqueue(
                    connection,
                    tenant,
                    "process_email",
                    f"gmail:{mailbox}:{message}",
                    {
                        "action": "record_screening_reply",
                        "mailbox": str(mailbox),
                        "provider_message": message,
                    },
                )
