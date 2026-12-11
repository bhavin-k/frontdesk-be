from hashlib import sha256
from uuid import UUID

from recruitment.common.models.database import Row
from recruitment.common.models.providers import DocumentConverter, MalwareScanner
from recruitment.common.services.database import LocalAssets, SharedDatabase
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.bulk_intake.models.records import missing
from recruitment.modules.document_processing.adapters.documents import DOCX, PDF, validate_file
from recruitment.modules.document_processing.services.document_processing import prepare_pdf
from recruitment.modules.document_processing.services.processor import _check_docx
from recruitment.modules.document_processing.services.render_process import render_preview


class DocumentPreviews:
    def __init__(
        self,
        database: SharedDatabase,
        storage: LocalAssets,
        scanner: MalwareScanner,
        converter: DocumentConverter,
    ) -> None:
        self.database = database
        self.storage = storage
        self.scanner = scanner
        self.converter = converter

    def page(self, tenant: UUID, file: UUID, number: int) -> Row:
        with self.database.transaction() as connection:
            row = connection.execute(
                """SELECT a.mime_type,a.sha256,a.metadata->'pages' AS pages
                   FROM frontdesk.assets a WHERE a.tenant_id=%s AND a.id=%s
                     AND a.deleted_at IS NULL AND a.metadata ? 'phase2_batch'
                     AND a.metadata->>'status' IN
                         ('draft','publishing','published','identity_review','matching','ready','archived')
                     AND (a.retention_expires_at IS NULL OR a.retention_expires_at>now())
                     AND NOT EXISTS (
                         SELECT 1 FROM frontdesk.resume_revisions r
                         JOIN frontdesk.candidates c
                           ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
                         WHERE r.tenant_id=a.tenant_id AND r.source_asset_id=a.id
                           AND c.retention_expires_at<=now()
                     )""",
                (tenant, file),
            ).fetchone()
        if row is None or not row["pages"] or not 1 <= number <= len(row["pages"]):
            raise missing()
        transcript = row["pages"][number - 1]["text"]
        result: Row = {"page": number, "text": transcript, "image": None, "words": []}
        try:
            content = self.storage.read(tenant, file)
            if sha256(content).digest() != row["sha256"]:
                return result
            mime = row["mime_type"]
            if mime not in {PDF, DOCX}:
                return result
            validate_file(content, mime)
            if mime == DOCX:
                _check_docx(content)
                content = self.converter.convert(content, mime)
                self.scanner.scan(content)
            return {**result, **render_preview(prepare_pdf(content, self.scanner), number)}
        except (OSError, AppError, ProviderError):
            return result
