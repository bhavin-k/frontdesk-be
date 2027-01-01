from fastapi import APIRouter

from recruitment.modules.ats.controllers import pipeline

router = APIRouter(prefix="/api/v1/tenants/{tenant_id}/ats", tags=["Applicant tracking"])
router.add_api_route("/pipeline", pipeline.list_pipeline, methods=["GET"])
router.add_api_route("/insights", pipeline.hiring_insights, methods=["GET"])
router.add_api_route("/insights/calls", pipeline.call_insights, methods=["GET"])
router.add_api_route("/insights/briefing", pipeline.hiring_briefing, methods=["POST"])
router.add_api_route(
    "/applications/{application}", pipeline.application_details_view, methods=["GET"]
)
router.add_api_route(
    "/applications/{application}/actions", pipeline.application_action, methods=["POST"]
)

router.add_api_route("/inbox", pipeline.hr_inbox, methods=["GET"])
router.add_api_route("/alerts/{alert}", pipeline.alert_decision, methods=["POST"])
router.add_api_route("/phones/{candidate}", pipeline.phone_decision, methods=["POST"])
router.add_api_route("/applications/{application}/mail", pipeline.send_message, methods=["POST"])
