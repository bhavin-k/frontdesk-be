import base64
import hmac
import json
import struct
import wave
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import time
from unittest.mock import MagicMock
from uuid import uuid4

import pymupdf
import pytest
from pydantic import SecretStr, ValidationError

from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.config import SARVAM_CHAT_BASE_URL, Settings
from recruitment.core.errors import ProviderError
from recruitment.modules.cv_matching.adapters.embeddings import (
    NATIVE_DIMENSIONS,
    SarvamEmbeddings,
    padded_vector,
)
from recruitment.modules.cv_matching.schemas.assessment import (
    MatchGrade,
    RoleAssessment,
    documented_experience,
    eligible_experience,
    enters_review,
    role_for_matching,
)
from recruitment.modules.cv_matching.services.matching import facts_for, verify_grade_evidence
from recruitment.modules.document_processing.adapters.documents import PDF
from recruitment.modules.document_processing.schemas.documents import (
    DocumentFacts,
    DocumentPage,
    Employment,
    Evidence,
)
from recruitment.modules.document_processing.services.render_process import (
    render_pages,
    render_preview,
)
from recruitment.modules.document_processing.services.visibility import visible_pages
from recruitment.modules.email.adapters.composio import ComposioMailbox
from recruitment.modules.email.adapters.outlook import read_reply
from recruitment.modules.email.services.composio_events import authenticated
from recruitment.modules.hr_review.services.evidence_review import evidence_review
from recruitment.modules.screening.schemas.information import InformationAnswer, InformationAnswers
from recruitment.modules.screening.schemas.question_sets import ImportedQuestions
from recruitment.modules.screening.services import booking, screening_result
from recruitment.modules.screening.services.information import authored_reply, verified_answers
from recruitment.modules.screening.services.recording_waveform import recording_waveform


@pytest.mark.parametrize("complete", [True, False])
def test_vision_transcription_checks_page_coverage_before_accepting(complete, monkeypatch):
    model = SarvamDocuments(None, 1)
    calls = []

    def provider(endpoint, body):
        calls.append((endpoint, body))
        if endpoint == "chat/completions":
            assert "response_format" not in body
            text = (
                "Candidate name"
                if body["reasoning_effort"] == "low"
                else "Candidate name\nBuilt REST APIs"
            )
            return {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}
        omitted = body["state"]["transcription"] == "Candidate name" or not complete
        return {"answers": {"omissions": {"noul": int(omitted)}}}

    monkeypatch.setattr(model, "post", provider)
    page = DocumentPage(number=1, image="data:image/jpeg;base64,fictional")
    if complete:
        assert model.transcribe(page, "Transcribe page.").text == "Candidate name\nBuilt REST APIs"
    else:
        with pytest.raises(ProviderError, match="INCOMPLETE_TRANSCRIPTION"):
            model.transcribe(page, "Transcribe page.")
    assert [
        body["reasoning_effort"] for endpoint, body in calls if endpoint == "chat/completions"
    ] == ["low", "high"]


@pytest.mark.parametrize("role", ["admin", "recruiter", "manager"])
def test_screening_transcript_diagnostics_are_admin_only(monkeypatch, role):
    database = MagicMock()
    connection = database.transaction.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = []
    connection.execute.return_value.fetchone.return_value = {"status": "succeeded"}
    attempt = uuid4()
    marker = {
        "event": "screening_flow_tool_called",
        "at": "2026-12-21T07:38:10Z",
        "action": "confirm_answer",
    }
    trace = {
        "live": {
            "events": [{**marker, "latency_ms": 100}, {"event": "pipecat_metric"}],
            "cost": {"subtotal": 1},
        },
        "grading": {"provider_request_id": "private"},
    }
    monkeypatch.setattr(
        screening_result,
        "attempt",
        lambda *_: {
            "id": attempt,
            "object_key": None,
            "answered_at": None,
            "ended_at": None,
            "trace": trace,
        },
    )
    response = screening_result.transcript(database, uuid4(), uuid4(), attempt, role=role)
    assert response["timeline_events"] == [marker]
    assert ("trace" in response) == (role == "admin")
    if role == "admin":
        assert response["trace"] == trace


def test_recording_waveform_uses_separate_audio_channels(tmp_path):
    path = tmp_path / "fictional.wav"
    frames = [(12000, 0)] * 80 + [(0, 15000)] * 80 + [(0, 0)] * 80
    with wave.open(str(path), "wb") as audio:
        audio.setparams((2, 2, 8000, 0, "NONE", ""))
        audio.writeframes(b"".join(struct.pack("<hh", *frame) for frame in frames))
    result = recording_waveform(path)
    assert [track["speaker"] for track in result["tracks"]] == ["candidate", "agent"]
    assert [track["active_percent"] for track in result["tracks"]] == [33, 33]
    assert result["quiet_percent"] == 33


def test_temporary_screening_slot_is_available_only_for_the_configured_application():
    application = uuid4()
    now = datetime(2026, 12, 17, 12, 3, tzinfo=UTC)
    start = now + timedelta(minutes=2)
    settings = Settings.model_construct(
        local_docker=True,
        ats_dial_enabled=True,
        screening_test_application_id=str(application),
        screening_test_slot=start,
        screening_test_numbers="+919876543210",
    )
    row = {"application_id": application, "booking_token_expires_at": now + timedelta(days=1)}

    assert booking.test_slot(settings, row, now) == start
    assert booking.test_slot(settings, {**row, "application_id": uuid4()}, now) is None
    assert booking.test_slot(settings, row, start) is None
    production = settings.model_copy(update={"environment": "production"})
    assert booking.test_slot(production, row, now) is None


def test_composio_signature_uses_the_literal_subscription_secret():
    secret = "fictional-composio-signing-secret"
    message_id = "msg_fixture"
    payload = b'{"type":"composio.trigger.message"}'
    now = int(time())

    def signature(stamp: int) -> str:
        message = f"{message_id}.{stamp}.".encode() + payload
        digest = hmac.digest(secret.encode(), message, "sha256")
        return "v1," + base64.b64encode(digest).decode("ascii")

    assert authenticated(payload, message_id, str(now), signature(now), secret)
    assert not authenticated(payload + b" ", message_id, str(now), signature(now), secret)
    expired = now - 301
    assert not authenticated(payload, message_id, str(expired), signature(expired), secret)


def test_question_import_schema_omits_patterns_and_still_rejects_blank_text():
    question = {
        "prompt_text": "  How do you test a retry?  ",
        "category": "technical",
        "rubric": [{"description": "Verifies that the operation runs once.", "points": 10}],
        "required": False,
        "allow_follow_up": True,
    }

    draft = ImportedQuestions.model_validate(
        {"name": "  Python screening  ", "questions": [question]}
    )

    assert '"pattern"' not in json.dumps(ImportedQuestions.model_json_schema())
    assert draft.name == "Python screening"
    assert draft.questions[0].prompt_text == "How do you test a retry?"
    with pytest.raises(ValidationError):
        ImportedQuestions.model_validate(
            {"name": draft.name, "questions": [{**question, "prompt_text": " \t "}]}
        )


def test_information_collection_keeps_grounded_negative_answers_and_ignores_quoted_history():
    message = "I can't relocate for this role.\n> My notice period is 30 days."
    extracted = InformationAnswers(
        answers=[
            InformationAnswer(
                field="relocation", value="No", quote="I can't relocate for this role."
            ),
            InformationAnswer(
                field="notice_period", value="30 days", quote="My notice period is 30 days."
            ),
        ]
    )

    answers = verified_answers(extracted, ["relocation", "notice_period"], authored_reply(message))

    assert answers == {"relocation": "I can't relocate for this role."}


def test_sarvam_gateway_reuses_the_provider_key_only_for_sarvam():
    key = SecretStr("fictional-sarvam-key")
    assert (
        Settings.model_construct(llm_base_url=SARVAM_CHAT_BASE_URL, sarvam_api_key=key).llm_key()
        == key
    )
    assert (
        Settings.model_construct(
            llm_base_url="https://example.com/v2", sarvam_api_key=key
        ).llm_key()
        is None
    )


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


@pytest.mark.parametrize(
    ("model_role", "score", "relevant_employment", "expected"),
    [
        ("unrelated", 0, [], "unrelated"),
        ("unrelated", 0, [0], "uncertain"),
        ("unrelated", 29, [], "unrelated"),
        ("unrelated", 30, [0], "uncertain"),
        ("unrelated", 49, [0], "uncertain"),
        ("unrelated", 50, [0], "adjacent"),
        ("unrelated", 62, [0, 1], "adjacent"),
        ("unrelated", 62, [], "uncertain"),
        ("unrelated", 69, [0], "adjacent"),
        ("unrelated", 70, [0], "related"),
        ("unrelated", 80, [0, 1], "related"),
        ("unrelated", 85, [0], "related"),
        ("unrelated", 85, [], "uncertain"),
        ("equivalent", 92, [0], "equivalent"),
        ("uncertain", 75, [0], "uncertain"),
    ],
)
def test_contradictory_role_label_cannot_veto_strong_overlap(
    model_role, score, relevant_employment, expected
):
    assessment = RoleAssessment(
        revision_id=uuid4(),
        role=model_role,
        percent=score,
        rationale="Assess the work described in the CV.",
        relevant_employment=relevant_employment,
    )
    assert role_for_matching(assessment) == expected


def test_canonical_documented_experience_counts_overlaps_once_and_flags_unclear_dates():
    cv = facts(
        employment=[
            employment("2024-01", "2024-04"),
            employment("2024-03", "2024-06"),
            employment("2024-07", None),
        ]
    )
    assert documented_experience(cv.model_dump()) == {"months": 5, "dates_incomplete": True}
    assert documented_experience(facts().model_dump()) is None


def test_recruiter_confirmed_experience_uses_the_same_six_month_tolerance():
    cv, jd = facts(), facts(minimum_months=36, relevant_months=36)
    role = RoleAssessment(
        revision_id=uuid4(),
        role="related",
        percent=80,
        rationale="Related technical work",
        relevant_employment=[],
    )
    today = date(2026, 12, 1)
    assert eligible_experience(cv, jd, role, today)[0] == "uncertain"
    assert eligible_experience(cv, jd, role, today, confirmed_total=30)[0] == "uncertain"
    assert (
        eligible_experience(cv, jd, role, today, confirmed_total=30, confirmed_relevant=29)[0]
        == "below"
    )
    status, record = eligible_experience(
        cv, jd, role, today, confirmed_total=30, confirmed_relevant=30
    )
    assert status == "pass"
    assert record["hr_confirmed_total_months"] == record["hr_confirmed_relevant_months"] == 30


def test_existing_cv_uses_visible_dates_when_extraction_missed_them():
    engineer = employment(None, None).model_copy(update={"role": "Software Engineer"})
    intern = engineer.model_copy(update={"role": "Software Engineer Intern"})
    cv = facts(employment=[engineer, intern])
    page_text = (
        "Experience\nSoftware Engineer            Jul 2026 - Present\nBuilt REST APIs\n"
        "Software Engineer Intern\nJan 2026 – Jul 2026\nBuilt REST APIs"
    )
    row = {
        "candidate_id": uuid4(),
        "extracted_data": {"facts": cv.model_dump(), "pages": [{"number": 1, "text": page_text}]},
    }
    resolved = facts_for(row)
    first, second = resolved.employment
    assert (first.start_month, first.end_month, first.current) == ("2026-07", None, True)
    assert (second.start_month, second.end_month, second.current) == ("2026-01", "2026-07", False)
    assert first.evidence.quote in page_text and second.evidence.quote in page_text
    role = RoleAssessment(
        revision_id=uuid4(),
        role="related",
        percent=85,
        rationale="Both roles documented API work.",
        relevant_employment=[0, 1],
    )
    status, evidence = eligible_experience(
        resolved, facts(minimum_months=12), role, date(2026, 12, 14)
    )
    assert status == "pass" and evidence["total_months"] == 11
    ambiguous_header = "\nSoftware Engineer            Jan 2024 - Apr 2024"
    row["extracted_data"]["pages"][0]["text"] += ambiguous_header
    assert facts_for(row).employment[0].start_month is None


def test_evidence_review_uses_saved_month_counts_and_quotes_both_revisions():
    employment_quote = "Software Development Engineer   January 2021 - June 2021"
    requirement = "Minimum 4 years of experience in Python backend development."
    cv = facts(
        employment=[
            employment(None, None).model_copy(
                update={
                    "evidence": Evidence(page=1, quote=employment_quote),
                }
            ),
        ]
    ).model_dump()
    cv_document = {
        "facts": cv,
        "pages": [
            {
                "number": 1,
                "text": employment_quote
                + "\nSoftware Development Engineer   July 2022 - June 2023",
            }
        ],
    }
    jd_document = {
        "facts": facts(required=[requirement]).model_dump(),
        "pages": [{"number": 1, "text": "Job title"}, {"number": 2, "text": requirement}],
    }
    context = {
        "experience": "uncertain",
        "total_months": 42,
        "minimum_months": 48,
        "relevant_months": 7,
        "required_relevant_months": 48,
    }
    review = evidence_review(context, cv_document, jd_document, datetime(2026, 12, 15, tzinfo=UTC))
    assert review["experience_checks"] == [
        {
            "kind": "relevant",
            "documented_months": 7,
            "required_months": 48,
            "accepted_months": 42,
            "requirement": {"quote": requirement, "page": 2},
        }
    ]
    assert review["date_excerpts"] == [{"page": 1, "quote": employment_quote}]
    assert review["jd_page_count"] == 2


def test_evidence_review_does_not_link_a_recruiter_edit_to_older_pdf_wording():
    edited_requirement = "Minimum 2 years of experience in FastAPI backend development."
    jd_document = {
        "facts": facts(required=[edited_requirement]).model_dump(),
        "pages": [
            {"number": 1, "text": "Minimum 4 years of experience in Python backend development."}
        ],
    }
    context = {"experience": "uncertain", "relevant_months": 7, "required_relevant_months": 24}
    review = evidence_review(context, {}, jd_document, datetime(2026, 12, 15, tzinfo=UTC))
    assert review["experience_checks"][0]["requirement"] == {
        "quote": edited_requirement,
        "page": None,
    }


def test_grade_keeps_grounded_quotes_and_requires_source_evidence():
    grade = MatchGrade.model_validate(
        {
            "score": "78.25",
            "depth_points": "24.50",
            "reason": "Documented API work.",
            "evidence": [
                {"page": 1, "quote": "Designed an async backend"},
                {"page": 2, "quote": "Built REST APIs"},
            ],
            "gaps": [],
        }
    )
    verified = verify_grade_evidence(grade, {1: "CV Overview", 2: "Built REST APIs for orders"})
    assert verified.score == grade.score
    assert [(item.page, item.quote) for item in verified.evidence] == [(2, "Built REST APIs")]
    with pytest.raises(ProviderError, match="UNSUPPORTED_GRADE_EVIDENCE"):
        verify_grade_evidence(grade, {1: "Built REST APIs for orders"})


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


@pytest.mark.parametrize("shared", [False, True])
def test_outlook_sends_in_original_thread_and_confirms_sent_copy(monkeypatch, shared):
    adapter = ComposioMailbox("fictional", fake=False)
    account = {"mailbox_address": "recruiting@example.com", "provider": "outlook"}
    if shared:
        account["provider_sync_cursor"] = "/users/recruiting@example.com/delta"
    calls = []
    responses = iter(
        [
            {"id": "draft"},
            {},
            {},
            {
                "value": [
                    {
                        "id": "sent",
                        "conversationId": "conversation",
                        "internetMessageId": "<real@outlook>",
                    },
                ]
            },
        ]
    )

    def proxy(mailbox, method, path, *, body=None):
        calls.append((method, path, body))
        return next(responses)

    monkeypatch.setattr(adapter, "outlook", proxy)
    message = {
        "id": uuid4(),
        "subject": "Re: Screening invitation for Upwork [a8637050]",
        "to_address": "candidate@example.com",
        "provider_thread_id": "conversation",
        "provider_parent_id": "parent/=",
    }
    assert adapter.send(account, message, "Please confirm your number") == {
        "id": "sent",
        "threadId": "conversation",
        "internetMessageId": "<real@outlook>",
    }
    root = "/users/recruiting%40example.com" if shared else "/me"
    assert calls[0][:2] == ("POST", root + "/messages/parent%2F%3D/createReply")
    assert calls[1][2]["subject"] == "Re: Screening invitation for Upwork"
    assert "a8637050" not in calls[1][2]["body"]["content"]
    assert calls[1][2]["toRecipients"] == [{"emailAddress": {"address": "candidate@example.com"}}]
    assert calls[1][2]["singleValueExtendedProperties"][0]["value"] == str(message["id"])
    assert calls[2][:2] == ("POST", root + "/messages/draft/send")
    assert calls[3][1].startswith(root + "/mailFolders/sentitems/messages?")


def test_outlook_read_reply_checks_recipient_and_returns_graph_conversation(monkeypatch):
    adapter = ComposioMailbox("fictional", fake=False)
    mail = {
        "id": "message",
        "conversationId": "conversation",
        "isDraft": False,
        "body": {"contentType": "text", "content": "Confirmed"},
        "subject": "Re: Screening",
        "from": {"emailAddress": {"address": "candidate@example.com"}},
        "toRecipients": [{"emailAddress": {"address": "Recruiting@example.com"}}],
    }
    monkeypatch.setattr(adapter, "outlook", lambda *args: mail)
    assert read_reply(adapter, {"mailbox_address": "other@example.com"}, "message") is None
    result = read_reply(adapter, {"mailbox_address": "recruiting@example.com"}, "message")
    assert result["sender"] == "candidate@example.com"
    assert result["threadId"] == "conversation"


def test_incoming_gmail_attachment_and_email_html(monkeypatch):
    from base64 import urlsafe_b64encode

    from recruitment.modules.email.adapters.incoming import (
        attachments,
        download,
        read_message,
    )
    from recruitment.modules.email.services.templates import frontdesk_email

    adapter = ComposioMailbox("fictional", fake=False)
    mailbox = {"provider": "gmail", "mailbox_address": "hr@example.com"}
    encoded = urlsafe_b64encode(b"PDF!").decode()
    responses = iter(
        [
            {
                "id": "message",
                "threadId": "thread",
                "labelIds": ["INBOX"],
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Candidate <sender@example.com>"},
                        {"name": "To", "value": "hr@example.com"},
                        {"name": "Subject", "value": "CV"},
                    ],
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": "Q1YgYXR0YWNoZWQu"}},
                        {
                            "mimeType": "application/pdf",
                            "filename": "resume.pdf",
                            "body": {"size": 4, "attachmentId": "attachment"},
                        },
                    ],
                },
            },
            {"data": encoded},
        ]
    )
    monkeypatch.setattr(adapter, "gmail", lambda *args, **kwargs: next(responses))
    message = read_message(adapter, mailbox, "message")
    assert message["sender"] == "sender@example.com"
    assert message["content"] == "CV attached."
    attachment = attachments(adapter, mailbox, message)[0]
    assert download(adapter, mailbox, message, attachment) == b"PDF!"
    with pytest.raises(ProviderError, match="FILE_SIZE"):
        download(adapter, mailbox, message, {"size": 10 * 1024 * 1024 + 1, "name": "too-big.pdf"})
    html = frontdesk_email(
        "Interview <script>", "Hello <candidate>\n\nhttps://example.com/screening-booking/abc"
    )
    assert "&lt;script&gt;" in html and "&lt;candidate&gt;" in html
    assert "Choose your screening time" in html and "Frontdesk" in html


def test_gmail_old_screening_reply_keeps_headers_without_visible_tag(monkeypatch):
    from base64 import urlsafe_b64decode
    from email import message_from_bytes, policy

    from recruitment.modules.email.services.templates import candidate_subject

    adapter = ComposioMailbox("fictional", fake=False)
    captured = {}

    def capture(_mailbox, _method, _path, *, body):
        captured.update(body)
        return {"id": "sent", "threadId": "original"}

    monkeypatch.setattr(adapter, "gmail", capture)
    adapter.send(
        {"provider": "gmail", "mailbox_address": "team@example.com"},
        {
            "subject": "Re: Screening invitation for Upwork [a8637050]",
            "to_address": "candidate@example.com",
            "provider_thread_id": "original",
            "internet_message_id": "<reply@example.com>",
            "in_reply_to": "<original@example.com>",
        },
        "Please confirm your availability.",
    )
    mime = message_from_bytes(urlsafe_b64decode(captured["raw"]), policy=policy.default)
    assert mime["Subject"] == "Re: Screening invitation for Upwork"
    assert mime["In-Reply-To"] == "<original@example.com>"
    assert captured["threadId"] == "original"
    assert "a8637050" not in mime.get_body().get_content()
    assert candidate_subject("Project [abcdef12]") == "Project [abcdef12]"


def test_screening_phone_must_be_an_indian_mobile():
    from recruitment.modules.screening.services.information import indian_phone, mask_phone

    assert indian_phone("+91 98765 43210") == "+919876543210"
    assert indian_phone("+91 22 2650 0000") == ""
    assert indian_phone("+1 415 555 2671") == ""
    assert mask_phone("+919876543210") == "+91 98•••••210"


def test_missed_call_email_names_the_masked_number_and_attempt_times():
    from recruitment.modules.screening.services.screening_mail_jobs import missed_call_body

    start = datetime(2026, 12, 31, 9, 30, tzinfo=UTC)
    calls = [
        {"to_phone_e164": "+919876543210", "outcome": "no_answer", "called_at": start + step}
        for step in (timedelta(minutes=minutes) for minutes in (0, 5, 10, 15))
    ]
    body = missed_call_body(calls)
    assert "+91 98•••••210 4 times between 3:00 PM and 3:15 PM IST on 31 Dec" in body
    assert "Wrong number? You can change it when you pick a new time." in body
    assert "once at 3:00 PM IST" in missed_call_body(calls[:1])
    callback = missed_call_body([{**calls[0], "outcome": "callback_requested"}])
    assert "wasn't a good time" in callback and "98•••••210" not in callback
