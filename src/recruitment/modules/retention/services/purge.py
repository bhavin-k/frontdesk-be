"""Erase candidates past retention and remove files whose records were already deleted."""

import logging
from pathlib import Path
from typing import Literal
from uuid import UUID

import psycopg

from recruitment.common.models.database import Connection
from recruitment.common.services.database import LocalAssets, SharedDatabase, lock
from recruitment.core.config import Settings
from recruitment.modules.screening.services.consent import erase_captures

logger = logging.getLogger(__name__)
type PurgeMode = Literal["enforce", "log"]
BATCH = 50
# A candidate HR is still working with keeps their data even if the retention date has passed.
ACTIVE_STAGES = ["shortlisted", "screening", "screened", "interview"]
DUE = """c.retention_expires_at<=now() AND c.redacted_at IS NULL
    AND NOT EXISTS (SELECT 1 FROM frontdesk.applications a
                    WHERE (a.tenant_id,a.candidate_id)=(c.tenant_id,c.id) AND a.stage=ANY(%s))
    AND NOT EXISTS (SELECT 1 FROM frontdesk.screenings s
                    WHERE (s.tenant_id,s.candidate_id)=(c.tenant_id,c.id)
                      AND s.status IN ('booked','in_progress'))"""


def purge_mode(settings: Settings) -> PurgeMode:
    if settings.retention_purge == "auto":
        return "enforce" if settings.environment == "production" else "log"
    return settings.retention_purge


class RetentionPurge:
    """Run from the scheduler, the one process that mounts recordings writable."""

    def __init__(
        self, database: SharedDatabase, storage: LocalAssets, recordings: Path, mode: PurgeMode
    ) -> None:
        self.database, self.storage, self.mode = database, storage, mode
        self.recordings = recordings.resolve()

    def run(self) -> bool:
        """Purge one batch and sweep deleted files; return whether more work is due now."""
        try:
            purged = self.purge() if self.mode == "enforce" else self.report()
            removed = self.remove_files()
        except psycopg.Error as error:
            # The type alone: driver messages can quote candidate values.
            logger.warning("retention.purge_failed error=%s", type(error).__name__)
            return False
        if purged or removed:
            logger.info(
                "retention.purged mode=%s candidates=%s files=%s", self.mode, purged, removed
            )
        return self.mode == "enforce" and BATCH in {purged, removed}

    def report(self) -> int:
        with self.database.transaction() as connection:
            row = connection.execute(
                f"SELECT count(*) AS due FROM frontdesk.candidates c WHERE {DUE}",
                (ACTIVE_STAGES,),
            ).fetchone()
        due = row["due"] if row else 0
        if due:
            logger.info("retention.purge_skipped mode=log candidates_due=%s", due)
        return 0

    def purge(self) -> int:
        with self.database.transaction() as connection:
            due = connection.execute(
                f"""SELECT c.tenant_id,c.id FROM frontdesk.candidates c WHERE {DUE}
                    ORDER BY c.retention_expires_at LIMIT %s""",
                (ACTIVE_STAGES, BATCH),
            ).fetchall()
        purged = 0
        for row in due:
            with self.database.transaction() as connection:
                lock(connection, f"phase2-tenant:{row['tenant_id']}")
                purged += redact_candidate(connection, row["tenant_id"], row["id"])
        return purged

    def remove_files(self) -> int:
        with self.database.transaction() as connection:
            rows = connection.execute(
                """SELECT tenant_id,id,bucket,object_key FROM frontdesk.assets
                   WHERE deleted_at IS NOT NULL AND storage_backend='local'
                     AND NOT metadata ? 'file_removed'
                     AND ((kind IN ('cv','jd') AND bucket='phase2')
                       OR (kind='call_recording' AND bucket='voice-recordings'))
                   ORDER BY deleted_at,id LIMIT %s""",
                (BATCH,),
            ).fetchall()
        removed = []
        for row in rows:
            path = (
                self.storage.path(row["tenant_id"], row["id"])
                if row["bucket"] == "phase2"
                else (self.recordings / row["object_key"]).resolve()
            )
            if row["bucket"] != "phase2" and path.parent != self.recordings:
                logger.warning("retention.file_outside_storage asset=%s", row["id"])
            else:
                try:
                    path.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning(
                        "retention.file_kept asset=%s error=%s", row["id"], type(error).__name__
                    )
                    continue
            removed.append(row)
        if removed:
            with self.database.transaction() as connection:
                for row in removed:
                    connection.execute(
                        """UPDATE frontdesk.assets SET metadata=metadata || '{"file_removed":true}'
                           WHERE tenant_id=%s AND id=%s""",
                        (row["tenant_id"], row["id"]),
                    )
        return len(removed)


def redact_candidate(connection: Connection, tenant: UUID, candidate: UUID) -> int:
    """Erase one candidate's personal data, keeping anonymous rows that reports count."""
    if not connection.execute(
        f"""UPDATE frontdesk.candidates c SET email=NULL,full_name=NULL,phone_e164=NULL,
                   phone_confirmed_at=NULL,pending_phone=NULL,email_verified_at=NULL,
                   redacted_at=now(),updated_at=now()
            WHERE c.tenant_id=%s AND c.id=%s AND {DUE} RETURNING c.id""",
        (tenant, candidate, ACTIVE_STAGES),
    ).fetchone():
        return 0
    connection.execute(
        "DELETE FROM frontdesk.phone_reviews WHERE tenant_id=%s AND candidate_id=%s",
        (tenant, candidate),
    )
    # CVs from this candidate's revisions or mail, unless another live candidate uses the file.
    connection.execute(
        """UPDATE frontdesk.assets a SET deleted_at=now(),original_filename=NULL,byte_length=0,
                  sha256=decode(repeat('00',32),'hex'),
                  metadata=jsonb_build_object('phase2_batch',a.metadata->>'phase2_batch',
                                              'status','deleted')
           WHERE a.tenant_id=%s AND a.kind='cv' AND a.deleted_at IS NULL
             AND (EXISTS (SELECT 1 FROM frontdesk.resume_revisions r
                          WHERE (r.tenant_id,r.source_asset_id)=(a.tenant_id,a.id)
                            AND r.candidate_id=%s)
               OR EXISTS (SELECT 1 FROM frontdesk.email_messages m
                          JOIN frontdesk.email_threads t
                            ON (t.tenant_id,t.id)=(m.tenant_id,m.thread_id)
                          WHERE (m.tenant_id,m.id)=(a.tenant_id,a.source_message_id)
                            AND t.candidate_id=%s))
             AND NOT EXISTS (SELECT 1 FROM frontdesk.resume_revisions r
                             JOIN frontdesk.candidates other
                               ON (other.tenant_id,other.id)=(r.tenant_id,r.candidate_id)
                             WHERE (r.tenant_id,r.source_asset_id)=(a.tenant_id,a.id)
                               AND other.id<>%s AND other.redacted_at IS NULL)""",
        (tenant, candidate, candidate, candidate),
    )
    connection.execute(
        """UPDATE frontdesk.cv_matches m SET evidence='[]',reason=NULL
           FROM frontdesk.resume_revisions r
           WHERE (m.tenant_id,m.resume_revision_id)=(r.tenant_id,r.id)
             AND r.tenant_id=%s AND r.candidate_id=%s""",
        (tenant, candidate),
    )
    connection.execute(
        """UPDATE frontdesk.resume_revisions SET extracted_data='{}',search_text='',
                  is_searchable=false,embedding=NULL,embedding_model=NULL,embedding_paths='{}'
           WHERE tenant_id=%s AND candidate_id=%s""",
        (tenant, candidate),
    )
    threads = """(t.candidate_id=%s OR EXISTS (SELECT 1 FROM frontdesk.screenings s
                  WHERE (s.tenant_id,s.email_thread_id)=(t.tenant_id,t.id)
                    AND s.candidate_id=%s))"""
    connection.execute(
        f"""UPDATE frontdesk.email_messages m SET subject='',body_text='',
                   from_address=CASE WHEN m.direction='inbound' THEN '' ELSE m.from_address END,
                   to_address=CASE WHEN m.direction='outbound' THEN '' ELSE m.to_address END
            FROM frontdesk.email_threads t
            WHERE (t.tenant_id,t.id)=(m.tenant_id,m.thread_id) AND t.tenant_id=%s
              AND {threads}""",
        (tenant, candidate, candidate),
    )
    connection.execute(
        f"""UPDATE frontdesk.email_threads t SET subject='',identity_conflict_note=NULL
            WHERE t.tenant_id=%s AND {threads}""",
        (tenant, candidate, candidate),
    )
    screenings = connection.execute(
        """UPDATE frontdesk.screenings SET information_answers='{}'
           WHERE tenant_id=%s AND candidate_id=%s RETURNING id""",
        (tenant, candidate),
    ).fetchall()
    for screening in screenings:
        erase_captures(connection, tenant, screening["id"])
    return 1
