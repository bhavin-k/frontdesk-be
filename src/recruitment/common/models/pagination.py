from typing import Literal

from psycopg import sql
from pydantic import BaseModel, Field

from recruitment.common.models.database import Connection, Row


class PageQuery(BaseModel):
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0)
    direction: Literal["asc", "desc"] = "desc"


def page_result(
    connection: Connection,
    query: sql.Composable,
    parameters: tuple[object, ...],
    order: sql.Composable,
    limit: int,
    offset: int,
) -> Row:
    rows = connection.execute(
        sql.SQL("""
            WITH filtered AS ({query}),
            page AS (SELECT * FROM filtered ORDER BY {order} LIMIT %s OFFSET %s)
            SELECT counts.total AS _total,page.*
            FROM (SELECT count(*) AS total FROM filtered) AS counts
            LEFT JOIN page ON true ORDER BY {order}
        """).format(query=query, order=order),
        (*parameters, limit, offset),
    ).fetchall()
    total = rows[0]["_total"]
    for row in rows:
        del row["_total"]
    return {
        "total": total,
        "items": [row for row in rows if row["id"] is not None],
        "limit": limit,
        "offset": offset,
    }


def page_order(column: str, direction: Literal["asc", "desc"]) -> sql.Composed:
    primary = (
        sql.SQL("lower({})").format(sql.Identifier("name"))
        if column == "name"
        else sql.Identifier(column)
    )
    return sql.SQL("{} {} NULLS LAST, id ASC").format(
        primary, sql.SQL("ASC" if direction == "asc" else "DESC")
    )
