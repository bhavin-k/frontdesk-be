"""Outlook drafts, delivery reconciliation, and inbound message retrieval."""

from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit

from recruitment.common.models.database import Row
from recruitment.core.errors import ProviderError
from recruitment.modules.email.adapters.composio import ComposioMailbox

DELIVERY_PROPERTY = "String {9b3fe9ee-5a99-4d33-9308-876a87ff8169} Name FrontdeskDelivery"
JUNK_FOLDERS = ("junkemail", "deleteditems")


def shared_root(mailbox_address: str) -> str:
    return f"/users/{quote(mailbox_address, safe='')}"


def root(mailbox: Row) -> str:
    return shared_root(mailbox["mailbox_address"]) if mailbox.get("provider_sync_cursor") else "/me"


def initial_cursor(mailbox_address: str, since: datetime) -> str:
    query = urlencode(
        {
            "$select": "id",
            "$filter": f"receivedDateTime ge {since.isoformat().replace('+00:00', 'Z')}",
        }
    )
    return f"{shared_root(mailbox_address)}/mailFolders/inbox/messages/delta?{query}"


def cursor_path(link: str) -> str:
    parsed = urlsplit(link)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "graph.microsoft.com"
        or not parsed.path.startswith("/v1.0/users/")
        or not parsed.path.endswith("/messages/delta")
    ):
        raise ProviderError("OUTLOOK_SYNC_CURSOR")
    return parsed.path.removeprefix("/v1.0") + "?" + parsed.query


def address(recipient: Row) -> str:
    email = recipient.get("emailAddress", {}) if isinstance(recipient, dict) else {}
    value = email.get("address") if isinstance(email, dict) else None
    return value.casefold() if isinstance(value, str) else ""


def result(message: Row) -> Row:
    return {
        "id": message.get("id"),
        "threadId": message.get("conversationId"),
        "internetMessageId": message.get("internetMessageId"),
    }


def in_junk(adapter: ComposioMailbox, mailbox: Row, message: Row) -> bool:
    """Tell whether Outlook filed the message as junk or deleted, like Gmail SPAM and TRASH."""
    folder = message.get("parentFolderId")
    return bool(folder) and any(
        adapter.outlook(mailbox, "GET", f"{root(mailbox)}/mailFolders/{name}?$select=id").get("id")
        == folder
        for name in JUNK_FOLDERS
    )


def reconcile(adapter: ComposioMailbox, mailbox: Row, message: Row) -> Row | None:
    query = urlencode(
        {
            "$filter": (
                "singleValueExtendedProperties/any(p: "
                f"p/id eq '{DELIVERY_PROPERTY}' and p/value eq '{message['id']}')"
            ),
            "$select": "id,conversationId,internetMessageId",
            "$top": 2,
        }
    )
    matches = adapter.outlook(
        mailbox, "GET", f"{root(mailbox)}/mailFolders/sentitems/messages?{query}"
    )
    values = matches.get("value", [])
    return result(values[0]) if len(values) == 1 else None


def send(adapter: ComposioMailbox, mailbox: Row, message: Row, body: str) -> Row:
    from recruitment.modules.email.services.templates import frontdesk_email

    payload = {
        "subject": message["subject"],
        "body": {"contentType": "html", "content": frontdesk_email(message["subject"], body)},
        "toRecipients": [{"emailAddress": {"address": message["to_address"]}}],
        "ccRecipients": [],
        "bccRecipients": [],
        "singleValueExtendedProperties": [
            {"id": DELIVERY_PROPERTY, "value": str(message["id"])},
        ],
    }
    if mailbox.get("provider_sync_cursor"):
        payload["from"] = {"emailAddress": {"address": mailbox["mailbox_address"]}}
    parent = message.get("provider_parent_id")
    messages = f"{root(mailbox)}/messages"
    if parent:
        draft = adapter.outlook(
            mailbox, "POST", f"{messages}/{quote(parent, safe='')}/createReply", body={}
        )
        draft_id = draft.get("id")
        if not isinstance(draft_id, str):
            raise ProviderError("OUTLOOK_DRAFT_RESPONSE")
        adapter.outlook(mailbox, "PATCH", f"{messages}/{quote(draft_id, safe='')}", body=payload)
    else:
        if not message["provider_thread_id"].startswith("pending:"):
            raise ProviderError("OUTLOOK_REPLY_PARENT_MISSING")
        draft = adapter.outlook(mailbox, "POST", messages, body=payload)
        draft_id = draft.get("id")
        if not isinstance(draft_id, str):
            raise ProviderError("OUTLOOK_DRAFT_RESPONSE")
    adapter.outlook(mailbox, "POST", f"{messages}/{quote(draft_id, safe='')}/send")
    # Graph's 202 only confirms acceptance. The sent copy supplies the real conversation ID.
    try:
        return reconcile(adapter, mailbox, message) or {}
    except ProviderError:
        # The message was accepted, so a failed lookup must not look like a rejected send.
        return {}


def read_reply(adapter: ComposioMailbox, mailbox: Row, provider_id: str) -> Row | None:
    fields = (
        "id,conversationId,internetMessageId,from,toRecipients,body,subject,isDraft,parentFolderId"
    )
    message = adapter.outlook(
        mailbox, "GET", f"{root(mailbox)}/messages/{quote(provider_id, safe='')}?$select={fields}"
    )
    body = message.get("body") or {}
    recipients = message.get("toRecipients") or []
    if (
        message.get("isDraft")
        or not isinstance(body, dict)
        or body.get("contentType", "").casefold() != "text"
        or not isinstance(body.get("content"), str)
        or mailbox["mailbox_address"] not in {address(item) for item in recipients}
        or in_junk(adapter, mailbox, message)
    ):
        return None
    return {
        **result(message),
        "sender": address(message.get("from", {})),
        "content": body["content"],
        "subject": message.get("subject") or "",
    }
