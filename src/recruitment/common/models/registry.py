"""Register authentication and workspace identities in the shared schema."""

from importlib import import_module

from recruitment.common.models.base import Base

for module in (
    "recruitment.common.models.tenant",
    "recruitment.common.models.tenant_member",
    "recruitment.modules.auth.models.auth_session",
    "recruitment.modules.auth.models.auth_token",
    "recruitment.modules.auth.models.login_attempt",
    "recruitment.modules.auth.models.user",
):
    import_module(module)

MODEL_METADATA = Base.metadata
