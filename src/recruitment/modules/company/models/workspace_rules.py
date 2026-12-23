from typing import Literal

from recruitment.common.models.contracts import StrictModel

Role = Literal["admin", "manager", "recruiter", "viewer"]


class MemberRoleUpdate(StrictModel):
    role: Role
