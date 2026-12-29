from fastapi import APIRouter

from recruitment.modules.bulk_intake.controllers import archive, batches, mail_review

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}/phase2", tags=["Bulk intake"])
router.add_api_route("/batches", batches.create_batch, methods=["POST"], status_code=201)
router.add_api_route("/batches", batches.recent, methods=["GET"])
router.add_api_route("/email-intake", mail_review.incoming_emails, methods=["GET"])
router.add_api_route(
    "/email-intake/{message_id}/reprocess", mail_review.reprocess, methods=["POST"]
)
router.add_api_route("/email-intake/clear", mail_review.clear_mail, methods=["POST"])
router.add_api_route("/summary", batches.summary, methods=["GET"])
router.add_api_route("/cvs", batches.cv_catalog, methods=["GET"])
router.add_api_route("/cvs/{revision}", batches.cv_details, methods=["GET"])
router.add_api_route("/cvs/{revision}/details", batches.update_details, methods=["PATCH"])
router.add_api_route("/cvs/{revision}/rematch", batches.rematch, methods=["POST"], status_code=202)
router.add_api_route("/batches/{batch}", batches.batch, methods=["GET"])
router.add_api_route(
    "/batches/{batch}/files/{file_id}", batches.upload, methods=["POST"], status_code=202
)
router.add_api_route("/files/{file}", batches.file_details, methods=["GET"])
router.add_api_route("/files/{file}/pages/{page}", batches.page, methods=["GET"])
router.add_api_route("/files/{file}/retry", batches.retry, methods=["POST"], status_code=202)
router.add_api_route("/files/{file}/identity", batches.confirm, methods=["PATCH"], status_code=202)
router.add_api_route(
    "/archive/{kind}/{document_id}/restore", archive.restore_item, methods=["POST"]
)
router.add_api_route("/archive/{kind}/{document_id}", archive.preview, methods=["GET"])
router.add_api_route("/archive/{kind}/{document_id}", archive.archive_item, methods=["POST"])
router.add_api_route(
    "/archive/{kind}/{document_id}", archive.delete_item, methods=["DELETE"], status_code=202
)
