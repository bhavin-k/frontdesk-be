from urllib.parse import urlencode
from uuid import UUID, uuid4

from redis import Redis
from redis.exceptions import LockError, RedisError

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.email.adapters.composio import TEST_MAILBOX_ADDRESS, mailer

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
        "MAILBOX_CONNECTION_UNAVAILABLE", "Gmail setup is temporarily unavailable.", 503
    )


def state_key(hr: ActorIdentity, state: UUID) -> str:
    return f"frontdesk:mailbox-link:{hr.tenant_id}:{hr.user_id}:{state}"


def user_id(hr: ActorIdentity) -> str:
    return f"frontdesk-workspace-{hr.tenant_id}"


def start(settings: Settings, hr: ActorIdentity) -> Row:
    require_admin(hr)
    state = uuid4()
    query = urlencode({"tenant": str(hr.tenant_id), "gmail_state": str(state)})
    callback = f"{settings.public_app_url.rstrip('/')}/api/recruitment/composio/callback?{query}"
    try:
        with redis_store(settings) as store:
            store.ping()
            account, url = mailer(settings).connect_link(user_id(hr), callback)
            store.set(state_key(hr, state), account, ex=LINK_TTL_SECONDS)
    except RedisError:
        raise connection_unavailable() from None
    return {"authorization_url": url}


def finish(database: SharedDatabase, settings: Settings, hr: ActorIdentity, state: UUID) -> Row:
    require_admin(hr)
    key = state_key(hr, state)
    try:
        with (
            redis_store(settings) as store,
            store.lock(f"{key}:processing", timeout=CALLBACK_LOCK_SECONDS, blocking_timeout=0),
        ):
            account = store.get(key)
            if not isinstance(account, str):
                raise AppError(
                    "MAILBOX_LINK_EXPIRED", "Start a new Gmail connection in Integrations.", 409
                )
            connected_user = user_id(hr)
            adapter = mailer(settings)
            address = adapter.verified_address(account, connected_user)
            if settings.composio_webhook_secret:
                adapter.subscribe_to_inbox(account)
            save_mailbox(database, hr, address, account, connected_user)
            store.delete(key)
    except LockError:
        raise AppError("MAILBOX_LINK_BUSY", "Gmail is already being connected.", 409) from None
    except RedisError:
        raise connection_unavailable() from None
    return {"address": address, "status": "active"}


def save_mailbox(
    database: SharedDatabase, hr: ActorIdentity, address: str, account: str, connected_user: str
) -> None:
    with database.transaction() as connection:
        actor = ensure_member(connection, hr)
        connection.execute(
            """UPDATE frontdesk.mailbox_connections SET mailbox_address=%s,is_primary=false
               WHERE tenant_id=%s AND provider='gmail' AND mailbox_address=%s
                 AND composio_connected_account_id=%s""",
            (TEST_MAILBOX_ADDRESS, hr.tenant_id, address, f"fake:{hr.tenant_id}"),
        )
        connection.execute(
            """UPDATE frontdesk.mailbox_connections SET is_primary=false
               WHERE tenant_id=%s AND is_primary""",
            (hr.tenant_id,),
        )
        connection.execute(
            """INSERT INTO frontdesk.mailbox_connections (
                   tenant_id,connected_by_member_id,provider,mailbox_address,composio_user_id,
                   composio_connected_account_id,status,is_primary,verified_at
               ) VALUES (%s,%s,'gmail',%s,%s,%s,'active',true,now())
               ON CONFLICT (tenant_id,provider,mailbox_address) DO UPDATE SET
                  connected_by_member_id=EXCLUDED.connected_by_member_id,
                  composio_user_id=EXCLUDED.composio_user_id,
                  composio_connected_account_id=EXCLUDED.composio_connected_account_id,
                  status='active',is_primary=true,verified_at=now(),updated_at=now()""",
            (hr.tenant_id, actor, address, connected_user, account),
        )
