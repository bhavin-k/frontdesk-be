"""Notice when a connected inbox stops working, tell HR once, and clear the alert on reconnect."""

import logging
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase
from recruitment.core.config import Settings
from recruitment.modules.bulk_intake.models.records import enqueue

logger = logging.getLogger(__name__)
# A provider rejection Composio cannot confirm becomes a reconnect request only if it lasts.
UNCONFIRMED_GRACE = timedelta(minutes=30)
PROVIDER_NAMES = {"gmail": "Gmail", "outlook": "Outlook"}
Sender = Callable[[str, str, str], None]


def auth_unconfirmed(database: SharedDatabase, tenant: UUID, mailbox: UUID, account: str) -> None:
    with database.transaction() as connection:
        row = connection.execute(
            """UPDATE frontdesk.mailbox_connections
               SET auth_failed_since=coalesce(auth_failed_since,now())
               WHERE tenant_id=%s AND id=%s AND composio_connected_account_id=%s
                 AND status='active'
               RETURNING auth_failed_since <= now() - %s AS lasting""",
            (tenant, mailbox, account, UNCONFIRMED_GRACE),
        ).fetchone()
        if row and row["lasting"]:
            require_reconnect(connection, tenant, mailbox, account)


def healthy(connection: Connection, tenant: UUID, mailbox: UUID) -> None:
    connection.execute(
        """UPDATE frontdesk.mailbox_connections SET auth_failed_since=NULL
           WHERE tenant_id=%s AND id=%s AND auth_failed_since IS NOT NULL""",
        (tenant, mailbox),
    )


def require_reconnect(connection: Connection, tenant: UUID, mailbox: UUID, account: str) -> None:
    """Stop using the inbox and ask HR to reconnect it, once per breakage."""
    row = connection.execute(
        """UPDATE frontdesk.mailbox_connections
           SET status='reconnect_required',auth_failed_since=NULL,updated_at=now()
           WHERE tenant_id=%s AND id=%s AND composio_connected_account_id=%s AND status='active'
           RETURNING provider,mailbox_address,updated_at AS broken_at""",
        (tenant, mailbox, account),
    ).fetchone()
    if not row:
        return
    logger.warning("mailbox.reconnect_required tenant=%s mailbox=%s", tenant, mailbox)
    breakage = int(row["broken_at"].timestamp())
    connection.execute(
        "INSERT INTO frontdesk.hr_alerts(tenant_id,label,mailbox_id) VALUES (%s,%s,%s)",
        (tenant, f"Reconnect the {inbox_name(row)} — new emails are not arriving", mailbox),
    )
    admins = connection.execute(
        """SELECT id FROM frontdesk.tenant_members
           WHERE tenant_id=%s AND role='admin' AND active""",
        (tenant,),
    ).fetchall()
    for admin in admins:
        enqueue(
            connection,
            tenant,
            "send_email",
            # One email per admin each time the inbox breaks.
            f"mailbox-reconnect:{mailbox}:{admin['id']}:{breakage}",
            {
                "action": "notify_mailbox_reconnect",
                "mailbox": str(mailbox),
                "member": str(admin["id"]),
            },
        )


def resolve_alerts(connection: Connection, tenant: UUID, mailbox: UUID) -> None:
    connection.execute(
        """UPDATE frontdesk.hr_alerts SET resolution='confirmed',resolved_at=now()
           WHERE tenant_id=%s AND mailbox_id=%s AND resolved_at IS NULL""",
        (tenant, mailbox),
    )


def inbox_name(mailbox: Row) -> str:
    return f"{PROVIDER_NAMES[mailbox['provider']]} inbox {mailbox['mailbox_address']}"


def reconnect_email(settings: Settings, workspace: str, mailbox: Row) -> tuple[str, str]:
    link = f"{settings.public_app_url.rstrip('/')}/dashboard/settings/integrations"
    subject = f"Action needed: reconnect the {PROVIDER_NAMES[mailbox['provider']]} inbox"
    body = (
        f"The {inbox_name(mailbox)} connected to {workspace} in Frontdesk has stopped working, "
        "usually because its password changed or access was removed.\n\n"
        "Until it is reconnected, Frontdesk cannot read new CVs or candidate replies, and "
        "screening emails wait instead of sending. Emails that arrive meanwhile are picked up "
        "after you reconnect.\n\n"
        f"Reconnect it here: {link}"
    )
    return subject, body


def notify_admin(
    database: SharedDatabase,
    settings: Settings,
    send: Sender,
    tenant: UUID,
    mailbox: UUID,
    member: UUID,
) -> None:
    with database.transaction() as connection:
        row = connection.execute(
            """SELECT m.provider,m.mailbox_address,t.name AS workspace,u.email
               FROM frontdesk.mailbox_connections m
               JOIN frontdesk.tenants t ON t.id=m.tenant_id
               JOIN frontdesk.tenant_members a ON a.tenant_id=m.tenant_id AND a.id=%s
               JOIN frontdesk.users u ON u.id=a.user_id
               WHERE m.tenant_id=%s AND m.id=%s AND m.status='reconnect_required'
                 AND a.role='admin' AND a.active""",
            (member, tenant, mailbox),
        ).fetchone()
    if not row:
        return
    subject, body = reconnect_email(settings, row["workspace"], row)
    send(row["email"], subject, body)
