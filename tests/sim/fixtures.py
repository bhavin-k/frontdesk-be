"""CV files and a Composio stand-in that serves Gmail and Outlook traffic over HTTP."""

import json
import re
from base64 import b64encode, urlsafe_b64encode
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import httpx
import pymupdf

from recruitment.modules.email.adapters import composio

from .persona import Persona

# Graph reports an attachment's size including its item metadata, not the decoded bytes.
OUTLOOK_METADATA_BYTES = 412
GMAIL_MESSAGE = re.compile(r"/gmail/v1/users/me/messages/([^/]+)$")
GMAIL_ATTACHMENT = re.compile(r"/gmail/v1/users/me/messages/([^/]+)/attachments/([^/]+)$")
OUTLOOK_MESSAGE = re.compile(r"/v1\.0/me/messages/([^/]+)$")
OUTLOOK_ATTACHMENTS = re.compile(r"/v1\.0/me/messages/([^/]+)/attachments$")
OUTLOOK_ATTACHMENT = re.compile(r"/v1\.0/me/messages/([^/]+)/attachments/([^/]+)$")


def cv_pdf(persona: Persona, *, cv_email: str | None = None, note: str = "") -> bytes:
    lines = [
        persona.name,
        f"{cv_email or persona.email} | {persona.phone} | {persona.city}",
        "",
        "Experience",
        f"{persona.title}, {persona.employer} ({persona.start} to {persona.end})",
        "Built REST APIs and owned PostgreSQL schema changes for order tracking.",
        "",
        "Skills",
        ", ".join(persona.skills),
        note,
    ]
    document = pymupdf.open()
    document.new_page().insert_text((56, 72), "\n".join(lines), fontsize=11)
    return document.tobytes()


class FakeComposio:
    """Answers ComposioMailbox proxy calls from in-memory mail, failing sends on request."""

    def __init__(self, mailbox_address: str) -> None:
        self.address = mailbox_address
        self.gmail: dict[str, dict] = {}
        self.outlook: dict[str, dict] = {}
        self.files: dict[tuple[str, str], bytes] = {}
        self.send_statuses: list[int] = []
        self.sent: list[dict] = []
        self.calls = 0

    def install(self, monkeypatch) -> None:
        real = httpx.Client
        transport = httpx.MockTransport(self.handle)
        monkeypatch.setattr(
            composio,
            "httpx",
            SimpleNamespace(
                Client=lambda **options: real(transport=transport, **options),
                HTTPError=httpx.HTTPError,
            ),
        )

    def deliver_gmail(
        self, message: str, sender: str, subject: str, body: str, files: dict[str, bytes]
    ) -> str:
        parts = [{"mimeType": "text/plain", "body": {"data": encode(body.encode())}}]
        for index, (name, content) in enumerate(files.items()):
            self.files[(message, f"att-{index}")] = content
            parts.append(
                {
                    "mimeType": "application/pdf",
                    "filename": name,
                    "body": {"size": len(content), "attachmentId": f"att-{index}"},
                }
            )
        self.gmail[message] = {
            "id": message,
            "threadId": f"thread-{message}",
            "labelIds": ["INBOX"],
            "internalDate": "1767225600000",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "From", "value": sender},
                    {"name": "To", "value": self.address},
                    {"name": "Subject", "value": subject},
                    {"name": "Message-ID", "value": f"<{message}@example.com>"},
                ],
                "parts": parts,
            },
        }
        return message

    def deliver_outlook(
        self, message: str, sender: str, subject: str, body: str, files: dict[str, bytes]
    ) -> str:
        for index, content in enumerate(files.values()):
            self.files[(message, f"att-{index}")] = content
        self.outlook[message] = {
            "message": {
                "id": message,
                "conversationId": f"thread-{message}",
                "internetMessageId": f"<{message}@example.com>",
                "from": {"emailAddress": {"address": sender}},
                "toRecipients": [{"emailAddress": {"address": self.address}}],
                "body": {"contentType": "text", "content": body},
                "subject": subject,
                "isDraft": False,
                "hasAttachments": bool(files),
                "receivedDateTime": "2026-12-31T10:00:00+00:00",
            },
            "attachments": [
                {
                    "id": f"att-{index}",
                    "name": name,
                    "size": len(content) + OUTLOOK_METADATA_BYTES,
                    "isInline": False,
                }
                for index, (name, content) in enumerate(files.items())
            ],
        }
        return message

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        call = json.loads(request.content)
        path = unquote(urlsplit(call["endpoint"]).path)
        if path.endswith("/gmail/v1/users/me/messages/send"):
            status = self.send_statuses.pop(0) if self.send_statuses else 200
            if status != 200:
                return envelope(status, {"error": {"code": status}})
            self.sent.append(call["body"])
            sent = len(self.sent)
            return envelope(200, {"id": f"sent-{sent}", "threadId": f"sent-thread-{sent}"})
        if match := GMAIL_ATTACHMENT.search(path):
            return envelope(200, {"data": encode(self.files[match.groups()])})
        if (match := GMAIL_MESSAGE.search(path)) and match[1] in self.gmail:
            return envelope(200, self.gmail[match[1]])
        if match := OUTLOOK_ATTACHMENT.search(path):
            return envelope(200, {"contentBytes": b64encode(self.files[match.groups()]).decode()})
        if match := OUTLOOK_ATTACHMENTS.search(path):
            return envelope(200, {"value": self.outlook[match[1]]["attachments"]})
        if (match := OUTLOOK_MESSAGE.search(path)) and match[1] in self.outlook:
            return envelope(200, self.outlook[match[1]]["message"])
        return envelope(404, {"error": {"code": 404}})


def envelope(status: int, data: dict) -> httpx.Response:
    return httpx.Response(200, json={"status": status, "data": data})


def encode(content: bytes) -> str:
    return urlsafe_b64encode(content).decode().rstrip("=")
