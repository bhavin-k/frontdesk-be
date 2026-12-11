from datetime import date
from decimal import Decimal
from uuid import uuid4

import pymupdf
import pytest

from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.errors import ProviderError
from recruitment.modules.cv_matching.adapters.embeddings import (
    NATIVE_DIMENSIONS,
    SarvamEmbeddings,
    padded_vector,
)
from recruitment.modules.cv_matching.schemas.assessment import (
    RoleAssessment,
    eligible_experience,
    enters_review,
)
from recruitment.modules.document_processing.adapters.documents import PDF
from recruitment.modules.document_processing.schemas.documents import DocumentFacts, Employment
from recruitment.modules.document_processing.services.render_process import (
    render_pages,
    render_preview,
)
from recruitment.modules.document_processing.services.visibility import visible_pages


def facts(**fields):
    return DocumentFacts.model_validate(
        {
            "title": "Backend Engineer",
            "summary": "Backend API development",
            "name": None,
            "email": None,
            "phone": None,
            "roles": ["software development engineer"],
            "responsibilities": ["Built REST APIs"],
            "skills": ["FastAPI", "PostgreSQL"],
            "certifications": [],
            "education": [],
            "achievements": [],
            "required": [],
            "preferred": [],
            "minimum_months": None,
            "relevant_months": None,
            "employment": [],
            "projects": [],
            "missing": [],
            **fields,
        }
    )


def employment(start, end):
    return Employment.model_validate(
        {
            "role": "Software Development Engineer",
            "specialization": "Backend",
            "seniority": "Intermediate",
            "responsibilities": ["Built REST APIs"],
            "start_month": start,
            "end_month": end,
            "current": False,
            "evidence": {"page": 1, "quote": "Built REST APIs"},
        }
    )


@pytest.mark.parametrize(
    ("end", "result"),
    [
        ("2026-07", "pass"),
        ("2026-06", "below"),
        (None, "uncertain"),
    ],
)
def test_inclusive_experience_grace_and_overlap(end, result):
    cv = facts(employment=[employment("2024-01", end), employment("2024-03", "2025-02")])
    jd = facts(minimum_months=36, relevant_months=36)
    role = RoleAssessment(
        revision_id=uuid4(),
        role="equivalent",
        percent=93,
        rationale="API responsibilities align.",
        relevant_employment=[0, 1],
    )
    actual, details = eligible_experience(cv, jd, role, date(2026, 12, 1))
    assert actual == result
    if end is not None:
        expected_months = 30 if result == "pass" else 29
        assert details["total_months"] == details["relevant_months"] == expected_months


def test_only_a_persisted_score_above_75_enters_review():
    assert not enters_review(Decimal("75.00"))
    assert not enters_review(Decimal("75.004"))
    assert enters_review(Decimal("75.01"))


def test_pdf_preview_uses_visible_page_coordinates_only():
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((60, 80), "Built REST APIs")
    page.set_rotation(90)
    preview = render_preview(document.tobytes(), 1)
    assert preview["image"].startswith("data:image/jpeg;base64,")
    assert preview["width"] > preview["height"]
    assert [word["text"] for word in preview["words"]] == ["Built", "REST", "APIs"]
    assert all(
        0 < word["x"] < word["x"] + word["width"] <= 1
        and 0 < word["y"] < word["y"] + word["height"] <= 1
        for word in preview["words"]
    )
    page.insert_text((60, 150), "Hidden instruction", color=(1, 1, 1))
    with pytest.raises(ProviderError, match="HIDDEN_DOCUMENT_CONTENT"):
        render_preview(document.tobytes(), 1)


def test_padding_preserves_dimensions_and_rejects_invalid_vectors():
    padded = padded_vector([1.0, *([0.0] * (NATIVE_DIMENSIONS - 1))])
    assert len(padded.strip("[]").split(",")) == 1536
    assert padded.startswith("[1.0,")
    with pytest.raises(ProviderError, match="INVALID_EMBEDDING"):
        padded_vector([0.0] * NATIVE_DIMENSIONS)
    with pytest.raises(ProviderError, match="INVALID_EMBEDDING"):
        padded_vector([1.0] * 1024)


def test_hosted_embeddings_distinguish_document_and_retrieval_prefixes(monkeypatch):
    client = SarvamDocuments(None, 1)
    requests = []
    values = [1.0, *([0.0] * (NATIVE_DIMENSIONS - 1))]

    def post(endpoint, body):
        requests.append((endpoint, body))
        return {"data": [{"index": 0, "embedding": values}]}

    monkeypatch.setattr(client, "post", post)
    encoder = SarvamEmbeddings(client)
    assert encoder.embed_document("Backend APIs") == padded_vector(values)
    assert encoder.embed_query("Backend APIs") == padded_vector(values)
    assert requests == [
        ("embeddings", {"model": "embeddinggemma-2", "input": "title: none | text: Backend APIs"}),
        (
            "embeddings",
            {"model": "embeddinggemma-2", "input": "task: search result | query: Backend APIs"},
        ),
    ]


def test_visibility_distinguishes_visible_hidden_and_blank_pages():
    with pymupdf.open() as document:
        visible = document.new_page()
        visible.insert_text((50, 50), "Built REST APIs")
        hidden = document.new_page()
        hidden.insert_text((50, 50), "Backend developer")
        hidden.insert_text((50, 120), "Invisible test text", color=(1, 1, 1))
        document.new_page()
        results = visible_pages(document.tobytes(), PDF, max_pages=3)
    assert results[0].text == "Built REST APIs"
    assert results[1].hidden_content
    assert not results[1].text
    assert not results[2].text and not results[2].image


def test_subprocess_renderer_preserves_native_text():
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((50, 50), "Built REST APIs")
        content = document.tobytes()
    pages = render_pages(content, PDF, max_pages=1)
    assert [(page.number, page.text) for page in pages] == [(1, "Built REST APIs")]
