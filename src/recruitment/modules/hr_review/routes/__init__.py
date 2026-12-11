from fastapi import APIRouter

from recruitment.modules.hr_review.controllers import matches

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}/phase2/matches", tags=["Match review"])
router.add_api_route("", matches.matches, methods=["GET"])
router.add_api_route("/{cv}/{jd}", matches.details, methods=["GET"])
router.add_api_route("/{cv}/{jd}/decision", matches.decide, methods=["POST"])
