from uuid import UUID

from sqlalchemy.orm import Mapped

from recruitment.common.models.base import Base, Owned


class FailedJob(Owned, Base):
    __tablename__ = "failed_jobs"
    job_id: Mapped[UUID]
    aggregate_id: Mapped[UUID]
    failure_code: Mapped[str]
