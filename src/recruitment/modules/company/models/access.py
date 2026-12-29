from recruitment.modules.company.models.workspace_rules import Role


def allowed(role: Role, method: str, resource: str) -> bool:
    if method in {"GET", "HEAD", "OPTIONS"}:
        return True
    if role == "viewer":
        return False
    if resource.startswith(("members", "retention-settings", "screening-hours")):
        return role == "admin"
    return True
