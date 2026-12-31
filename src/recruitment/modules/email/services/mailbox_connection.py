import json
from datetime import UTC, datetime
from urllib.parse import urlencode
from uuid import UUID, uuid4

from redis import Redis
from redis.exceptions import LockError, RedisError

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.email.adapters.composio import TEST_MAILBOX_ADDRESS, mailer
from recruitment.modules.email.adapters.outlook import initial_cursor, shared_root
from recruitment.modules.email.services import mailbox_health

LINK_TTL_SECONDS = 900
CALLBACK_LOCK_SECONDS = 90


def require_admin(hr: ActorIdentity) -> None:
    if hr.role != "admin":
        raise AppError("FORBIDDEN", "Ask a workspace administrator to connect the inbox.", 403)


def redis_store(settings: Settings) -> Redis:
    if not settings.redis_url:
        raise connection_unavailable()
    return Redis.from_url(
        settings.redis_url.get_secret_value(), decode_responses=True, socket_timeout=3
    )


def connection_unavailable() -> AppError:
    return AppError(
        "MAILBOX_CONNECTION_UNAVAILABLE", "Mailbox setup is temporarily unavailable.", 503
    )


def state_key(hr: ActorIdentity, state: UUID, provider: str) -> str:
    if provider == "gmail":
        return f"frontdesk:mailbox-link:{hr.tenant_id}:{hr.user_id}:{state}"
    return f"frontdesk:mailbox-link:{hr.tenant_id}:{hr.user_id}:{provider}:{state}"


def user_id(hr: ActorIdentity) -> str:
    return f"frontdesk-workspace-{hr.tenant_id}"


def start(
    settings: Settings,
    hr: ActorIdentity,
    provider: str = "gmail",
    shared_address: str | None = None,
) -> Row:
    require_admin(hr)
    auth_config = settings.composio_outlook_auth_config_id if provider == "outlook" else ""
    if shared_address:
        if provider != "outlook" or not settings.composio_outlook_shared_auth_config_id:
            raise AppError(
                "SHARED_MAILBOX_NOT_CONFIGURED", "Shared Outlook mailbox setup is unavailable.", 409
            )
        auth_config = settings.composio_outlook_shared_auth_config_id
        shared_address = shared_address.casefold()
    state = uuid4()
    query = urlencode(
        {
            "tenant": str(hr.tenant_id),
            "mailbox_state": str(state),
            "provider": provider,
        }
    )
    callback = f"{settings.public_app_url.rstrip('/')}/api/recruitment/composio/callback?{query}"
    try:
        with redis_store(settings) as store:
            store.ping()
            account, url = mailer(settings).connect_link(
                user_id(hr), callback, provider, auth_config
            )
            value = json.dumps({"account": account, "shared_address": shared_address})
            store.set(state_key(hr, state, provider), value, ex=LINK_TTL_SECONDS)
    except RedisError:
        raise connection_unavailable() from None
    return {"authorization_url": url}


def finish(
    database: SharedDatabase,
    settings: Settings,
    hr: ActorIdentity,
    state: UUID,
    provider: str = "gmail",
) -> Row:
    require_admin(hr)
    key = state_key(hr, state, provider)
    try:
        with (
            redis_store(settings) as store,
            store.lock(f"{key}:processing", timeout=CALLBACK_LOCK_SECONDS, blocking_timeout=0),
        ):
            account = store.get(key)
            if not isinstance(account, str):
                raise AppError(
                    "MAILBOX_LINK_EXPIRED", "Start a new mailbox connection in Integrations.", 409
                )
            pending = json.loads(account) if account.startswith("{") else {"account": account}
            account = pending["account"]
            shared_address = pending.get("shared_address")
            connected_user = user_id(hr)
            adapter = mailer(settings)
            address = adapter.verified_address(account, connected_user, provider)
            trigger = None
            cursor = None
            if shared_address:
                adapter.outlook(
                    {"composio_connected_account_id": account, "composio_user_id": connected_user},
                    "GET",
                    f"{shared_root(shared_address)}/mailFolders/inbox?$select=id",
                )
                address = shared_address
            if provider == "outlook":
                # Outlook is polled, so mail that arrives while it is disconnected is not lost.
                mailbox_root = shared_root(address) if shared_address else "/me"
                cursor = initial_cursor(mailbox_root, datetime.now(UTC))
            elif settings.composio_webhook_secret:
                trigger = adapter.subscribe_to_inbox(account, provider)
            save_mailbox(
                database,
                hr,
                address,
                account,
                connected_user,
                provider,
                trigger,
                cursor,
                shared=bool(shared_address),
            )
            store.delete(key)
    except LockError:
        raise AppError(
            "MAILBOX_LINK_BUSY", "The mailbox is already being connected.", 409
        ) from None
    except RedisError:
        raise connection_unavailable() from None
    return {"address": address, "status": "active"}


def save_mailbox(
    database: SharedDatabase,
    hr: ActorIdentity,
    address: str,
    account: str,
    connected_user: str,
    provider: str = "gmail",
    trigger: str | None = None,
    cursor: str | None = None,
    *,
    shared: bool = False,
) -> None:
    with database.transaction() as connection:
        actor = ensure_member(connection, hr)
        lock(connection, f"phase2-tenant:{hr.tenant_id}")
        connection.execute(
            """UPDATE frontdesk.mailbox_connections SET mailbox_address=%s,is_primary=false
               WHERE tenant_id=%s AND provider=%s AND mailbox_address=%s
                 AND composio_connected_account_id=%s""",
            (TEST_MAILBOX_ADDRESS, hr.tenant_id, provider, address, f"fake:{hr.tenant_id}"),
        )
        primary = connection.execute(
            """SELECT provider,mailbox_address FROM frontdesk.mailbox_connections
               WHERE tenant_id=%s AND is_primary AND status='active'
                 AND NOT starts_with(composio_connected_account_id,'fake:')""",
            (hr.tenant_id,),
        ).fetchone()
        is_primary = not primary or (
            primary["provider"] == provider and primary["mailbox_address"] == address
        )
        saved = connection.execute(
            """INSERT INTO frontdesk.mailbox_connections (
                   tenant_id,connected_by_member_id,provider,mailbox_address,composio_user_id,
                   composio_connected_account_id,composio_trigger_id,provider_sync_cursor,
                   status,is_primary,verified_at,shared
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'active',%s,now(),%s)
               ON CONFLICT (tenant_id,provider,mailbox_address) DO UPDATE SET
                  connected_by_member_id=EXCLUDED.connected_by_member_id,
                  composio_user_id=EXCLUDED.composio_user_id,
                  composio_connected_account_id=EXCLUDED.composio_connected_account_id,
                  composio_trigger_id=EXCLUDED.composio_trigger_id,
                  -- Keeping the old cursor reads the mail that arrived while disconnected.
                  provider_sync_cursor=CASE
                      WHEN EXCLUDED.provider_sync_cursor IS NULL THEN NULL
                      WHEN mailbox_connections.shared<>EXCLUDED.shared
                          THEN EXCLUDED.provider_sync_cursor
                      ELSE coalesce(mailbox_connections.provider_sync_cursor,
                                    EXCLUDED.provider_sync_cursor) END,
                  shared=EXCLUDED.shared,auth_failed_since=NULL,
                  status='active',is_primary=EXCLUDED.is_primary,verified_at=now(),updated_at=now()
               RETURNING id""",
            (
                hr.tenant_id,
                actor,
                provider,
                address,
                connected_user,
                account,
                trigger,
                cursor,
                is_primary,
                shared,
            ),
        ).fetchone()
        if saved:
            mailbox_health.resolve_alerts(connection, hr.tenant_id, saved["id"])


def select_primary(database: SharedDatabase, hr: ActorIdentity, mailbox: UUID) -> Row:
    require_admin(hr)
    with database.transaction() as connection:
        lock(connection, f"phase2-tenant:{hr.tenant_id}")
        selected = connection.execute(
            """SELECT id FROM frontdesk.mailbox_connections WHERE tenant_id=%s AND id=%s
               AND status='active' AND NOT starts_with(composio_connected_account_id,'fake:')""",
            (hr.tenant_id, mailbox),
        ).fetchone()
        if not selected:
            raise AppError("MAILBOX_UNAVAILABLE", "Connect this mailbox first.", 404)
        connection.execute(
            "UPDATE frontdesk.mailbox_connections SET is_primary=false WHERE tenant_id=%s",
            (hr.tenant_id,),
        )
        connection.execute(
            "UPDATE frontdesk.mailbox_connections SET is_primary=true WHERE tenant_id=%s AND id=%s",
            (hr.tenant_id, mailbox),
        )
    return {"status": "active"}


def disconnect(
    database: SharedDatabase, settings: Settings, hr: ActorIdentity, mailbox: UUID
) -> Row:
    require_admin(hr)
    with database.transaction() as connection:
        lock(connection, f"phase2-tenant:{hr.tenant_id}")
        row = connection.execute(
            """UPDATE frontdesk.mailbox_connections SET status='disconnected',is_primary=false,
                      updated_at=now()
               WHERE tenant_id=%s AND id=%s
                 AND NOT starts_with(composio_connected_account_id,'fake:')
               RETURNING composio_connected_account_id""",
            (hr.tenant_id, mailbox),
        ).fetchone()
        if not row:
            raise AppError("MAILBOX_UNAVAILABLE", "This mailbox is unavailable.", 404)
        mailbox_health.resolve_alerts(connection, hr.tenant_id, mailbox)
        connection.execute(
            """UPDATE frontdesk.mailbox_connections SET is_primary=true WHERE tenant_id=%s AND id=(
                   SELECT id FROM frontdesk.mailbox_connections
                   WHERE tenant_id=%s AND status='active'
                     AND NOT starts_with(composio_connected_account_id,'fake:')
                   ORDER BY is_primary DESC,created_at,id LIMIT 1
               )""",
            (hr.tenant_id, hr.tenant_id),
        )
    provider_disconnected = True
    try:
        mailer(settings).disconnect(row["composio_connected_account_id"])
    except (AppError, ProviderError):
        provider_disconnected = False
    return {"status": "disconnected", "provider_disconnected": provider_disconnected}
