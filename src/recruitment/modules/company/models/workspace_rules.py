from typing import Annotated, Literal

from pydantic import Field, model_validator

from recruitment.common.models.contracts import StrictModel

Role = Literal["admin", "recruiter"]


class MemberRoleUpdate(StrictModel):
    role: Role


# Python weekday numbers: Monday is 0 and Sunday is 6.
Weekday = Annotated[int, Field(ge=0, le=6, strict=True)]
EVERY_DAY = tuple(range(7))


class ScreeningHours(StrictModel):
    days: list[Weekday] = Field(default=list(EVERY_DAY), min_length=1, max_length=7)
    start: int = Field(default=600, ge=0, le=1410, multiple_of=30, strict=True)
    end: int = Field(default=1140, ge=30, le=1440, multiple_of=30, strict=True)

    @model_validator(mode="after")
    def ordered(self) -> "ScreeningHours":
        if self.end <= self.start:
            raise ValueError("Closing time must be after opening time.")
        if len(set(self.days)) != len(self.days):
            raise ValueError("Choose each day once.")
        return self
