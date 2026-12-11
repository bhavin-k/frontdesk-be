from dataclasses import dataclass
from uuid import UUID

from psycopg.types.json import Jsonb

from recruitment.common.models.database import Connection, Row


@dataclass(frozen=True, slots=True)
class AuditEvent:
    id: UUID
    tenant: UUID
    actor: UUID
    event_type: str
    target_type: str
    target: UUID
    data: Row
    reason: str | None = None


def append(connection: Connection, event: AuditEvent) -> Row | None:
    return connection.execute(
        """INSERT INTO frontdesk.audit_events
           (tenant_id,id,actor_member_id,event_type,target_type,target_id,reason,after_data)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (tenant_id,id) DO NOTHING
           RETURNING id,after_data,reason,occurred_at,actor_member_id""",
        (
            event.tenant,
            event.id,
            event.actor,
            event.event_type,
            event.target_type,
            event.target,
            event.reason,
            Jsonb(event.data),
        ),
    ).fetchone()
