from recruitment.modules.company.models.workspace_rules import Role


def allowed(role: Role, method: str, resource: str) -> bool:
    # A test booking link lets whoever opens it book the call as the candidate.
    if role == "viewer" and resource.endswith("/test-link"):
        return False
    if method in {"GET", "HEAD", "OPTIONS"}:
        return True
    if role == "viewer":
        return False
    if resource.startswith(("members", "retention-settings", "screening-hours", "voice-settings")):
        return role == "admin"
    return True
