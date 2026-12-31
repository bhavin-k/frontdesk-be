"""Verify Composio notifications and queue the scoped mailbox message lookup."""

import base64
import hmac
import json
import re
from time import time

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.bulk_intake.models.records import enqueue
from recruitment.modules.email.adapters.composio import INBOX_TRIGGERS

MAX_WEBHOOK_BYTES = 16 * 1024 * 1024
MAX_EVENT_SKEW = 300
GMAIL_MESSAGE_ID = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
OUTLOOK_MESSAGE_ID = re.compile(r"^[A-Za-z0-9_+/=-]{1,1024}$")


def authenticated(payload: bytes, message_id: str, stamp: str, signature: str, secret: str) -> bool:
    try:
        if not secret or not message_id or abs(time() - int(stamp)) > MAX_EVENT_SKEW:
            return False
    except ValueError:
        return False
    signed = message_id.encode() + b"." + stamp.encode() + b"." + payload
    expected = base64.b64encode(hmac.digest(secret.encode(), signed, "sha256")).decode("ascii")
    return any(
        part.startswith("v1,") and hmac.compare_digest(part[3:], expected)
        for part in signature.split()
    )


def queue(database: SharedDatabase, event: Row) -> Row:
    metadata = event.get("metadata")
    data = event.get("data")
    if (
        event.get("type") != "composio.trigger.message"
        or not isinstance(metadata, dict)
        or not isinstance(data, dict)
    ):
        return {"accepted": True}
    provider = next(
        (name for name, slug in INBOX_TRIGGERS.items() if slug == metadata.get("trigger_slug")),
        None,
    )
    if not provider:
        return {"accepted": True}
    pattern = OUTLOOK_MESSAGE_ID if provider == "outlook" else GMAIL_MESSAGE_ID
    account = metadata.get("connected_account_id")
    message = data.get("message_id") or data.get("id") or data.get("messageId")
    if (
        not isinstance(account, str)
        or not isinstance(message, str)
        or not pattern.fullmatch(message)
    ):
        return {"accepted": True}
    with database.transaction() as connection:
        row = connection.execute(
            # Outlook inboxes with a delta cursor are polled; their webhook IDs differ from it.
            """SELECT id,tenant_id FROM frontdesk.mailbox_connections
               WHERE composio_connected_account_id=%s AND status='active' AND provider=%s
                 AND (provider='gmail' OR provider_sync_cursor IS NULL)""",
            (account, provider),
        ).fetchone()
        if row:
            enqueue(
                connection,
                row["tenant_id"],
                "process_email",
                f"{provider}:{row['id']}:{message}",
                {
                    "action": "record_screening_reply",
                    "mailbox": str(row["id"]),
                    "provider_message": message,
                },
            )
    return {"accepted": True}


async def receive(request: Request, database: SharedDatabase, settings: Settings) -> Row:
    key = settings.composio_webhook_secret
    if settings.composio_mode != "live" or not key or not key.get_secret_value():
        raise AppError("WEBHOOK_DISABLED", "The Composio webhook is unavailable.", 404)
    buffer = bytearray()
    try:
        async for chunk in request.stream():
            buffer.extend(chunk)
            if len(buffer) > MAX_WEBHOOK_BYTES:
                raise AppError("WEBHOOK_TOO_LARGE", "The event exceeds the size limit.", 413)
    except ClientDisconnect:
        raise AppError("WEBHOOK_INCOMPLETE", "The notification was disconnected.", 400) from None
    payload = bytes(buffer)
    if not authenticated(
        payload,
        request.headers.get("webhook-id", ""),
        request.headers.get("webhook-timestamp", ""),
        request.headers.get("webhook-signature", ""),
        key.get_secret_value(),
    ):
        raise AppError("INVALID_SIGNATURE", "The webhook signature is invalid.", 401)
    try:
        event = json.loads(payload)
    except (ValueError, UnicodeError):
        raise AppError("INVALID_EVENT", "The webhook event is invalid.", 422) from None
    return await run_in_threadpool(queue, database, event if isinstance(event, dict) else {})
