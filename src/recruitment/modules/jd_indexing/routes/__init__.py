from fastapi import APIRouter

from recruitment.modules.jd_indexing.controllers import jds

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}/phase2/jds", tags=["JD indexing"])
router.add_api_route("", jds.catalog, methods=["GET"])
router.add_api_route("", jds.create_opening, methods=["POST"], status_code=201)
router.add_api_route("/{opening}", jds.draft, methods=["GET"])
router.add_api_route("/{opening}", jds.revise, methods=["PATCH"])
router.add_api_route("/{opening}/status", jds.change_status, methods=["PATCH"])
router.add_api_route("/{opening}/publish", jds.publish, methods=["POST"], status_code=202)
