from base64 import b64decode, urlsafe_b64decode
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from urllib.parse import quote

from recruitment.common.models.database import Row
from recruitment.core.errors import ProviderError
from recruitment.modules.document_processing.adapters.documents import MAX_BYTES
from recruitment.modules.email.adapters.composio import ComposioMailbox
from recruitment.modules.email.adapters.outlook import address, in_junk, result, root

MAX_BODY_CHARS = 12000


def received_time(value: object, *, gmail: bool = False) -> datetime | None:
    try:
        if gmail and isinstance(value, (int, str)):
            return datetime.fromtimestamp(int(value) / 1000, UTC)
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None
    return None


class PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.hidden = True
        elif tag in {"br", "p", "div", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = False

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def html_text(value: str) -> str:
    reader = PlainText()
    reader.feed(value)
    return "".join(reader.parts).strip()


def parts(payload: Row) -> list[Row]:
    return [payload, *(child for part in payload.get("parts", []) for child in parts(part))]


def decode(value: str, *, gmail: bool = False, limit: int = MAX_BYTES) -> bytes:
    if len(value) > ((limit + 2) // 3) * 4 + 4:
        raise ProviderError("FILE_SIZE")
    try:
        raw = (
            urlsafe_b64decode(value + "=" * (-len(value) % 4))
            if gmail
            else b64decode(value, validate=True)
        )
    except ValueError:
        raise ProviderError("INVALID_DOCUMENT") from None
    if len(raw) > limit:
        raise ProviderError("FILE_SIZE")
    return raw


def read_message(adapter: ComposioMailbox, mailbox: Row, provider_id: str) -> Row | None:
    identifier = quote(provider_id, safe="")
    if mailbox["provider"] == "outlook":
        remote = adapter.outlook(
            mailbox,
            "GET",
            f"{root(mailbox)}/messages/{identifier}?"
            "$select=id,conversationId,internetMessageId,from,toRecipients,ccRecipients,"
            "body,subject,isDraft,hasAttachments,internetMessageHeaders,receivedDateTime,"
            "parentFolderId",
        )
        headers = {
            h["name"].casefold(): h["value"] for h in remote.get("internetMessageHeaders", [])
        }
        sender = address(remote.get("from", {}))
        recipients = {
            address(r) for r in remote.get("toRecipients", []) + remote.get("ccRecipients", [])
        }
        body = remote.get("body") or {}
        content = str(body.get("content", ""))
        if body.get("contentType", "").casefold() == "html":
            content = html_text(content)
        if remote.get("isDraft") or in_junk(adapter, mailbox, remote):
            return None
        message = {
            **result(remote),
            "subject": remote.get("subject") or "",
            "content": content,
            "has_attachments": bool(remote.get("hasAttachments")),
            "attachments": [],
            "received_at": received_time(remote.get("receivedDateTime")),
        }
    else:
        remote = adapter.gmail(mailbox, "GET", f"/messages/{identifier}?format=full")
        if set(remote.get("labelIds", [])) & {"SPAM", "TRASH", "SENT", "DRAFT"}:
            return None
        payload = remote.get("payload") or {}
        headers = {h["name"].casefold(): h["value"] for h in payload.get("headers", [])}
        sender = parseaddr(headers.get("from", ""))[1].casefold()
        recipient_headers = [
            headers[key] for key in ("to", "cc", "delivered-to") if headers.get(key)
        ]
        recipients = {email.casefold() for _, email in getaddresses(recipient_headers)}
        documents: list[Row] = []
        plain: list[str] = []
        html: list[str] = []
        for part in parts(payload):
            body = part.get("body") or {}
            filename = part.get("filename")
            if filename:
                documents.append(
                    {
                        "name": filename,
                        "size": body.get("size", 0),
                        "id": body.get("attachmentId"),
                        "data": body.get("data"),
                    }
                )
            elif body.get("data") and part.get("mimeType") in {"text/plain", "text/html"}:
                value = decode(body["data"], gmail=True, limit=MAX_BYTES).decode("utf-8", "replace")
                (plain if part["mimeType"] == "text/plain" else html).append(value[:MAX_BODY_CHARS])
        message = {
            "id": remote.get("id") or provider_id,
            "threadId": remote.get("threadId"),
            "internetMessageId": headers.get("message-id", ""),
            "subject": headers.get("subject", ""),
            "content": "\n".join(plain) if plain else html_text("\n".join(html)),
            "has_attachments": bool(documents),
            "attachments": documents,
            "received_at": received_time(remote.get("internalDate"), gmail=True),
        }
    if (
        not sender
        or sender == mailbox["mailbox_address"]
        or mailbox["mailbox_address"] not in recipients
    ):
        return None
    if not message.get("threadId"):
        return None
    return {
        **message,
        "sender": sender,
        "content": message["content"][:MAX_BODY_CHARS],
        "automated": headers.get("auto-submitted", "no").casefold() != "no"
        or headers.get("precedence", "").casefold() in {"bulk", "list", "junk"},
    }


def attachments(adapter: ComposioMailbox, mailbox: Row, message: Row) -> list[Row]:
    if mailbox["provider"] != "outlook":
        return list(message["attachments"])
    if not message["has_attachments"]:
        return []
    path = f"{root(mailbox)}/messages/{quote(message['id'], safe='')}/attachments"
    response = adapter.outlook(mailbox, "GET", path + "?$select=id,name,size,isInline&$top=30")
    return [
        {"id": item["id"], "name": item["name"], "size": item["size"]}
        for item in response.get("value", [])
        if not item.get("isInline") and item.get("id")
    ]


def download(adapter: ComposioMailbox, mailbox: Row, message: Row, attachment: Row) -> bytes:
    if attachment["size"] > MAX_BYTES:
        raise ProviderError("FILE_SIZE")
    message_id = quote(message["id"], safe="")
    if mailbox["provider"] == "outlook":
        path = (
            f"{root(mailbox)}/messages/{message_id}/attachments/{quote(attachment['id'], safe='')}"
        )
        item = adapter.outlook(mailbox, "GET", path + "?$select=contentBytes")
        return decode(item.get("contentBytes", ""))
    data = attachment.get("data")
    if not data and attachment.get("id"):
        item = adapter.gmail(
            mailbox, "GET", f"/messages/{message_id}/attachments/{quote(attachment['id'], safe='')}"
        )
        data = item.get("data")
    return decode(data or "", gmail=True)
