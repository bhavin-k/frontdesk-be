from typing import Annotated, Literal

from pydantic import BaseModel, Field


class DeleteConfirmation(BaseModel):
    confirmed: Literal[True]
    matches: Annotated[int, Field(ge=0, strict=True)]
    applications: Annotated[int, Field(ge=0, strict=True)]
