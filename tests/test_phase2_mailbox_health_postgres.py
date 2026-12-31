"""A broken inbox is flagged once, HR hears about it, and a reconnect catches up and clears it."""

from uuid import uuid4

import pytest
from test_phase2_postgres import database as postgres_database
from test_phase2_postgres import tenant

from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.ats.services.desk import inbox
from recruitment.modules.email.adapters.composio import AUTH_UNCONFIRMED, ComposioMailbox
from recruitment.modules.email.services import gmail_polling, mailbox_health, outlook_polling
from recruitment.modules.email.services.mailbox_connection import disconnect, save_mailbox, user_id

database = postgres_database
pytestmark = pytest.mark.integration
LIVE = Settings.model_construct(
    composio_mode="live", public_app_url="https://frontdesk.example.com"
)


def connected(database, owner, provider="gmail"):
    account = f"ca_{uuid4().hex}"
    address = f"{provider}-{uuid4().hex[:8]}@example.com"
    save_mailbox(database, owner, address, account, user_id(owner), provider)
    with database.transaction() as connection:
        return connection.execute(
            """SELECT * FROM frontdesk.mailbox_connections
               WHERE tenant_id=%s AND composio_connected_account_id=%s""",
            (owner.tenant_id, account),
        ).fetchone()


def state(database, owner, mailbox):
    with database.transaction() as connection:
        box = connection.execute(
            """SELECT status,auth_failed_since,last_synced_at,provider_sync_cursor
               FROM frontdesk.mailbox_connections WHERE tenant_id=%s AND id=%s""",
            (owner.tenant_id, mailbox["id"]),
        ).fetchone()
        alerts = connection.execute(
            """SELECT label,resolved_at FROM frontdesk.hr_alerts
               WHERE tenant_id=%s AND mailbox_id=%s ORDER BY created_at""",
            (owner.tenant_id, mailbox["id"]),
        ).fetchall()
        emails = connection.execute(
            """SELECT payload->>'member' AS member FROM frontdesk.workflow_jobs
               WHERE tenant_id=%s AND payload->>'action'='notify_mailbox_reconnect'""",
            (owner.tenant_id,),
        ).fetchall()
    return box, alerts, emails


def fail_gmail(monkeypatch, error):
    def gmail(*args, **kwargs):
        raise error

    monkeypatch.setattr(ComposioMailbox, "gmail", gmail)


def test_expired_gmail_alerts_hr_once_and_reconnect_catches_up(database, monkeypatch):
    owner = tenant()
    mailbox = connected(database, owner)
    monkeypatch.setattr(ComposioMailbox, "gmail", lambda *args, **kwargs: {"messages": []})
    gmail_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    synced = state(database, owner, mailbox)[0]["last_synced_at"]

    fail_gmail(monkeypatch, AppError("MAILBOX_RECONNECT", "Reconnect the recruiting inbox.", 409))
    gmail_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    gmail_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    box, alerts, emails = state(database, owner, mailbox)
    assert box["status"] == "reconnect_required"
    assert [alert["label"] for alert in alerts] == [
        f"Reconnect the Gmail inbox {mailbox['mailbox_address']} — new emails are not arriving"
    ]
    assert emails == [{"member": str(owner.member_id)}]
    banner = inbox(database, owner.tenant_id)["reconnect"]
    assert [row["address"] for row in banner] == [mailbox["mailbox_address"]]

    save_mailbox(database, owner, mailbox["mailbox_address"], f"ca_{uuid4().hex}", user_id(owner))
    box, alerts, _ = state(database, owner, mailbox)
    assert box["status"] == "active"
    # The next poll reads from the last good sync, so mail sent while broken still arrives.
    assert box["last_synced_at"] == synced
    assert alerts[0]["resolved_at"] is not None
    assert inbox(database, owner.tenant_id)["reconnect"] == []


def test_unconfirmed_rejection_waits_before_asking_for_reconnect(database, monkeypatch):
    owner = tenant()
    mailbox = connected(database, owner)
    fail_gmail(monkeypatch, ProviderError(AUTH_UNCONFIRMED, retryable=True))
    with pytest.raises(ProviderError):
        gmail_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    box, alerts, _ = state(database, owner, mailbox)
    assert box["status"] == "active" and box["auth_failed_since"] is not None and not alerts

    monkeypatch.setattr(ComposioMailbox, "gmail", lambda *args, **kwargs: {"messages": []})
    gmail_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    assert state(database, owner, mailbox)[0]["auth_failed_since"] is None

    fail_gmail(monkeypatch, ProviderError(AUTH_UNCONFIRMED, retryable=True))
    with database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.mailbox_connections
               SET auth_failed_since=now()-%s-interval '1 minute' WHERE id=%s""",
            (mailbox_health.UNCONFIRMED_GRACE, mailbox["id"]),
        )
    with pytest.raises(ProviderError):
        gmail_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    box, alerts, _ = state(database, owner, mailbox)
    assert box["status"] == "reconnect_required" and len(alerts) == 1


def test_admin_email_names_the_inbox_and_stops_after_reconnect(database, monkeypatch):
    owner = tenant()
    mailbox = connected(database, owner)
    with database.transaction() as connection:
        mailbox_health.require_reconnect(
            connection, owner.tenant_id, mailbox["id"], mailbox["composio_connected_account_id"]
        )
    sent = []

    def send(to, subject, body):
        sent.append((to, subject, body))

    mailbox_health.notify_admin(
        database, LIVE, send, owner.tenant_id, mailbox["id"], owner.member_id
    )
    [(to, subject, body)] = sent
    assert to == owner.email
    assert subject == "Action needed: reconnect the Gmail inbox"
    assert mailbox["mailbox_address"] in body
    assert "https://frontdesk.example.com/dashboard/settings/integrations" in body

    disconnect(database, LIVE, owner, mailbox["id"])
    assert all(alert["resolved_at"] for alert in state(database, owner, mailbox)[1])
    mailbox_health.notify_admin(
        database, LIVE, send, owner.tenant_id, mailbox["id"], owner.member_id
    )
    assert len(sent) == 1


def test_personal_outlook_is_polled_from_its_own_inbox(database, monkeypatch):
    owner = tenant()
    mailbox = connected(database, owner, "outlook")
    calls = []

    def outlook(self, account, method, path, **kwargs):
        calls.append(path)
        return {
            "value": [{"id": "AAMk-personal"}],
            "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders('inbox')"
            "/messages/delta?$deltatoken=next",
        }

    monkeypatch.setattr(ComposioMailbox, "outlook", outlook)
    outlook_polling.schedule(database)
    outlook_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    started = state(database, owner, mailbox)[0]["provider_sync_cursor"]
    assert started.startswith("/me/mailFolders/inbox/messages/delta?")
    outlook_polling.sync(database, LIVE, owner.tenant_id, mailbox["id"])
    assert calls == [started]
    with database.transaction() as connection:
        jobs = connection.execute(
            """SELECT payload->>'action' AS action,payload->>'provider_message' AS message
               FROM frontdesk.workflow_jobs WHERE tenant_id=%s ORDER BY created_at""",
            (owner.tenant_id,),
        ).fetchall()
    assert {"action": "poll_outlook", "message": None} in jobs
    assert {"action": "record_screening_reply", "message": "AAMk-personal"} in jobs
    assert state(database, owner, mailbox)[0]["provider_sync_cursor"] == (
        "/me/mailFolders('inbox')/messages/delta?$deltatoken=next"
    )
