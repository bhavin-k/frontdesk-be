from recruitment.modules.company.models.workspace_rules import Role

ADMIN_CHANGES = (
    "members",
    "member-invites",
    "retention-settings",
    "screening-hours",
    "voice-settings",
)


def allowed(role: Role, method: str, resource: str) -> bool:
    if method in {"GET", "HEAD", "OPTIONS"} or not resource.startswith(ADMIN_CHANGES):
        return True
    return role == "admin"
