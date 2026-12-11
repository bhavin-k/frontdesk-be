import math
from typing import Literal

from recruitment.common.services.observability import annotate, observe, token_usage
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.errors import ProviderError

MODEL = "embeddinggemma-2"
EMBEDDING_VERSION = f"{MODEL}:search-prefixes:zero-pad-1536-v1"
NATIVE_DIMENSIONS = 768
STORED_DIMENSIONS = 1536
DOCUMENT_PREFIX = "title: none | text: "
QUERY_PREFIX = "task: search result | query: "


def padded_vector(values: list[float]) -> str:
    if (
        len(values) != NATIVE_DIMENSIONS
        or any(
            isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v)
            for v in values
        )
        or not any(values)
    ):
        raise ProviderError("INVALID_EMBEDDING")
    return (
        "[" + ",".join(map(str, [*values, *([0] * (STORED_DIMENSIONS - NATIVE_DIMENSIONS))])) + "]"
    )


class SarvamEmbeddings:
    def __init__(self, sarvam: SarvamDocuments) -> None:
        self.sarvam = sarvam

    def embed_document(self, text: str) -> str:
        return self._embed(DOCUMENT_PREFIX + text, "document")

    def embed_query(self, text: str) -> str:
        return self._embed(QUERY_PREFIX + text, "query")

    def _embed(self, text: str, purpose: Literal["document", "query"]) -> str:
        with observe(
            "phase2.embedding",
            model=MODEL,
            as_type="embedding",
            input_fields={"purpose": purpose},
            encoding_version=EMBEDDING_VERSION,
            purpose=purpose,
        ) as span:
            response = self.sarvam.post("embeddings", {"model": MODEL, "input": text})
            annotate(span, usage=token_usage(response.get("usage")))
            items = response.get("data")
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                raise ProviderError("SARVAM_INVALID_EMBEDDING", retryable=True)
            first = items[0]
            values = first.get("embedding")
            if (
                type(first.get("index")) is not int
                or first["index"] != 0
                or not isinstance(values, list)
            ):
                raise ProviderError("SARVAM_INVALID_EMBEDDING", retryable=True)
            vector = padded_vector(values)
            annotate(span, output={"stored_dimensions": STORED_DIMENSIONS})
            return vector
