from typing import Literal

from pydantic import Field, model_validator

from recruitment.common.models.contracts import StrictModel

Role = Literal["admin", "manager", "recruiter", "viewer"]


class MemberRoleUpdate(StrictModel):
    role: Role


class ScreeningHours(StrictModel):
    start: int = Field(default=600, ge=0, le=1410, multiple_of=30, strict=True)
    end: int = Field(default=1140, ge=30, le=1440, multiple_of=30, strict=True)

    @model_validator(mode="after")
    def ordered(self) -> "ScreeningHours":
        if self.end <= self.start:
            raise ValueError("Closing time must be after opening time.")
        return self
