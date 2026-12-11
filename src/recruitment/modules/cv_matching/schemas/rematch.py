from uuid import UUID

from pydantic import BaseModel


class RematchRequest(BaseModel):
    request_id: UUID
