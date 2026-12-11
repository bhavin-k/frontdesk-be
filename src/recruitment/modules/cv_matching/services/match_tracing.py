from recruitment.common.models.database import Row
from recruitment.common.services.observability import TraceValue


def ranked_documents(rows: list[Row], *, jobs: bool) -> list[TraceValue]:
    """Report the database's result order using the IDs used by the dashboard."""
    documents: list[TraceValue] = []
    for rank, row in enumerate(rows, start=1):
        document: dict[str, TraceValue] = {
            "rank": rank,
            "revision_id": str(row["id"]),
            "score": float(row["retrieval_score"]),
        }
        if row["source_asset_id"]:
            document["file_id"] = str(row["source_asset_id"])
        if jobs:
            document["opening_id"] = str(row["opening_id"])
        else:
            document["candidate_id"] = str(row["candidate_id"])
        documents.append(document)
    return documents
