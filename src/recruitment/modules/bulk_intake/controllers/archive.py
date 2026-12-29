from uuid import UUID

from recruitment.common.api.dependencies import HR, Feature
from recruitment.common.models.database import Row
from recruitment.modules.bulk_intake.models.archive import DocumentKind, document, impact
from recruitment.modules.bulk_intake.schemas.archive import DeleteConfirmation
from recruitment.modules.bulk_intake.services.archive import archive, request_deletion, restore


def preview(kind: DocumentKind, document_id: UUID, hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        item = document(connection, hr.tenant_id, kind, document_id)
        return impact(connection, hr.tenant_id, item)


def archive_item(kind: DocumentKind, document_id: UUID, hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        return archive(connection, hr, kind, document_id)


def restore_item(kind: DocumentKind, document_id: UUID, hr: HR, feature: Feature) -> Row:
    with feature.database.transaction() as connection:
        return restore(connection, hr, kind, document_id)


def delete_item(
    kind: DocumentKind,
    document_id: UUID,
    confirmation: DeleteConfirmation,
    hr: HR,
    feature: Feature,
) -> Row:
    with feature.database.transaction() as connection:
        return request_deletion(connection, hr, kind, document_id, confirmation)
