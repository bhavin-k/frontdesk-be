"""Keep bounded conversation memory in the screening reply checkpoint."""

from datetime import datetime
from typing import TypedDict
from uuid import UUID

from pydantic import Field

from recruitment.common.models.database import Row
from recruitment.common.services.database import SharedDatabase
from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.modules.document_processing.schemas.documents import Contract
from recruitment.modules.document_processing.services.processor import prompt
from recruitment.modules.screening.services.information import authored_reply

MAX_THREAD_CONTEXT = 8
MAX_CONTEXT_CHARS = 1000
SUMMARY_BATCH_SIZE = 12
MAX_SUMMARY_SOURCE_CHARS = 2000
MAX_SUMMARY_CHARS = 3000


class ConversationSummary(Contract):
    summary: str = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)


class ConversationMemory(TypedDict):
    thread_id: str
    summary: str
    through: tuple[str, str] | None


def recent_history(database: SharedDatabase, tenant: UUID, message: UUID, reply: Row) -> list[Row]:
    with database.transaction() as connection:
        return connection.execute(
            """SELECT id,coalesce(sent_at,created_at) AS occurred_at,direction,
                      left(body_text,%s) AS body_text
               FROM frontdesk.email_messages
               WHERE tenant_id=%s AND thread_id=%s AND mailbox_id=%s
                 AND (coalesce(sent_at,created_at),id)<(%s,%s)
                 AND delivery_status IN ('received','sent')
               ORDER BY occurred_at DESC,id DESC LIMIT %s""",
            (
                MAX_CONTEXT_CHARS,
                tenant,
                reply["thread_id"],
                reply["mailbox_id"],
                reply["created_at"],
                message,
                MAX_THREAD_CONTEXT,
            ),
        ).fetchall()


def message_context(rows: list[Row]) -> list[dict[str, str]]:
    return [
        {
            "direction": row["direction"],
            "body_text": authored_reply(row["body_text"])
            if row["direction"] == "inbound"
            else row["body_text"],
        }
        for row in rows
    ]


def summarize_history(
    database: SharedDatabase,
    sarvam: SarvamDocuments,
    tenant: UUID,
    reply: Row,
    history: list[Row],
    memory: ConversationMemory | None,
) -> ConversationMemory:
    thread_id = str(reply["thread_id"])
    if not memory or memory["thread_id"] != thread_id:
        memory = {"thread_id": thread_id, "summary": "", "through": None}
    if len(history) < MAX_THREAD_CONTEXT:
        return {"thread_id": thread_id, "summary": "", "through": None}
    cutoff = history[-1]
    through = memory["through"]
    if through and (datetime.fromisoformat(through[0]), UUID(through[1])) >= (
        cutoff["occurred_at"],
        cutoff["id"],
    ):
        # A delayed older reply must only see messages preceding it.
        memory = {"thread_id": thread_id, "summary": "", "through": None}
        through = None
    while True:
        through_at, through_id = through or (None, None)
        with database.transaction() as connection:
            older = connection.execute(
                """SELECT id,coalesce(sent_at,created_at) AS occurred_at,direction,
                          left(body_text,%s) AS body_text
                   FROM frontdesk.email_messages
                   WHERE tenant_id=%s AND thread_id=%s AND mailbox_id=%s
                     AND delivery_status IN ('received','sent')
                     AND (coalesce(sent_at,created_at),id)<(%s,%s)
                     AND (%s::timestamptz IS NULL OR
                          (coalesce(sent_at,created_at),id)>(%s::timestamptz,%s::uuid))
                   ORDER BY occurred_at,id LIMIT %s""",
                (
                    MAX_SUMMARY_SOURCE_CHARS,
                    tenant,
                    reply["thread_id"],
                    reply["mailbox_id"],
                    cutoff["occurred_at"],
                    cutoff["id"],
                    through_at,
                    through_at,
                    through_id,
                    SUMMARY_BATCH_SIZE,
                ),
            ).fetchall()
        if not older:
            return memory
        result = sarvam.generate(
            ConversationSummary,
            prompt("ats-screening-summary-v1.txt"),
            [
                data_part(
                    {"previous_summary": memory["summary"], "messages": message_context(older)}
                )
            ],
            max_tokens=1200,
        )
        last = older[-1]
        through = (last["occurred_at"].isoformat(), str(last["id"]))
        memory = {"thread_id": thread_id, "summary": result.summary, "through": through}
