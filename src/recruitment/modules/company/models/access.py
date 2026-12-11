"""Company role policy. Provider callbacks authenticate separately."""

from recruitment.modules.company.models.workspace_rules import Role


def allowed(role: Role, method: str, resource: str) -> bool:
    if method in {"GET", "HEAD", "OPTIONS"}:
        return True
    if method == "POST" and resource.startswith("alerts/") and resource.endswith("/read"):
        return True
    if role == "viewer":
        return False
    if resource.endswith(("/publication", "/ranking-rubric")):
        return role in {"admin", "manager"}
    if resource.startswith("email-templates"):
        return role in {"admin", "manager"}
    if resource.startswith(("members", "retention-settings", "company-settings")):
        return role == "admin"
    # Recruiters may connect, sync, reconnect and disconnect the company inbox.
    if resource.startswith(("dictionaries", "screening-settings", "agent-settings")):
        return role in {"admin", "manager"}
    return True
