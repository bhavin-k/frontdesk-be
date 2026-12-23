from sqlalchemy import text
from sqlalchemy.orm import Session

from recruitment.core.errors import AppError


def advisory_lock(session: Session, scope: str) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"), {"scope": scope}
    )


def missing() -> AppError:
    return AppError("RESOURCE_NOT_FOUND", "The requested record was not found.", 404)
