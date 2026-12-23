from uuid import UUID

from psycopg import sql

from recruitment.common.models.database import Connection, Row
from recruitment.modules.bulk_intake.models.catalog import CV_CATALOG
from recruitment.modules.hr_review.services.review import score_distribution
from recruitment.modules.jd_indexing.models.catalog import CATALOG


def intake_metrics(connection: Connection, tenant: UUID) -> Row:
    jds = connection.execute(
        sql.SQL("SELECT count(*) AS total FROM ({}) jobs").format(CATALOG),
        (tenant, tenant, "", None, None, None, None),
    ).fetchone()
    cvs = connection.execute(
        sql.SQL("SELECT count(*) AS total FROM ({}) cvs").format(CV_CATALOG),
        (tenant, None, None, None, ""),
    ).fetchone()
    distribution = score_distribution(connection, tenant)
    return {
        "total_jds": jds["total"] if jds else 0,
        "total_cvs": cvs["total"] if cvs else 0,
        "score_bands": distribution,
        "cvs_above_threshold": distribution.get("75-100", 0),
    }
