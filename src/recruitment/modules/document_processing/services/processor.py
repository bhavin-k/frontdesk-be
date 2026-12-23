import re
import unicodedata
from collections import Counter
from importlib.resources import files
from io import BytesIO
from zipfile import ZipFile

from recruitment.common.models.contracts import Extraction, Page
from recruitment.common.models.providers import DocumentConverter, MalwareScanner
from recruitment.common.services.observability import annotate, observe
from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.core.errors import ProviderError
from recruitment.modules.document_processing.adapters.documents import DOCX, PDF, validate_file
from recruitment.modules.document_processing.adapters.pdf_safety import MAX_PAGES
from recruitment.modules.document_processing.schemas.documents import (
    MAX_DOCUMENT_PAGES,
    MAX_TEXT_CHARS,
    DocumentFacts,
    DocumentKind,
    DocumentPage,
)
from recruitment.modules.document_processing.services.document_processing import prepare_pdf
from recruitment.modules.document_processing.services.employment_dates import (
    recover_employment_dates,
)
from recruitment.modules.document_processing.services.render_process import render_pages

TEXT_LAYER_MISMATCH_WORDS = 4


def prompt(name: str) -> str:
    return files("recruitment.prompts").joinpath(name).read_text(encoding="utf-8")


def normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _tokens(text: str) -> Counter[str]:
    return Counter(re.findall(r"\w+", normalized(text)))


def _layer_disagrees(native: str, visible: str) -> bool:
    if not native:
        return False
    native_words = _tokens(native)
    extra = sum((native_words - _tokens(visible)).values())
    return extra >= TEXT_LAYER_MISMATCH_WORDS and extra * 5 > sum(native_words.values())


def _check_docx(content: bytes) -> None:
    with ZipFile(BytesIO(content)) as archive:
        for item in archive.infolist():
            path = item.filename.replace("\\", "/")
            if path.startswith("/") or ":" in path or ".." in path.split("/"):
                raise ProviderError("UNSAFE_DOCUMENT_PATH")
            if path.startswith(("word/embeddings/", "word/activeX/")):
                raise ProviderError("ACTIVE_DOCUMENT_CONTENT")


class SarvamPageExtractor:
    """Adapt native text and remote visual transcription to the legacy extraction contract."""

    def __init__(self, sarvam: SarvamDocuments) -> None:
        self.sarvam = sarvam

    def transcripts(self, pages: list[DocumentPage]) -> list[Page]:
        result = []
        for page in pages:
            text = page.text
            if page.image:
                answer = self.sarvam.transcribe(page, prompt("document-transcript-v1.txt"))
                if not answer.readable or not any(c.isalnum() for c in answer.text):
                    raise ProviderError("UNREADABLE_DOCUMENT_PAGE")
                text = answer.text
                if _layer_disagrees(page.unverified_text, text):
                    raise ProviderError("TEXT_LAYER_DISAGREEMENT")
            result.append(Page(number=page.number, text=text))
        if sum(len(page.text) for page in result) > MAX_TEXT_CHARS:
            raise ProviderError("EXTRACTED_TEXT_TOO_LARGE")
        return result

    def extract(self, content: bytes, mime_type: str) -> Extraction:
        pages = render_pages(content, mime_type, max_pages=MAX_PAGES)
        if any(page.hidden_content for page in pages):
            raise ProviderError("HIDDEN_DOCUMENT_CONTENT")
        return Extraction(pages=self.transcripts(pages), method="sarvam-visible-pages-v1")


class DocumentProcessor:
    def __init__(
        self, sarvam: SarvamDocuments, scanner: MalwareScanner, converter: DocumentConverter
    ) -> None:
        self.sarvam = sarvam
        self.scanner = scanner
        self.converter = converter

    def read_email_profile(self, content: bytes) -> tuple[DocumentFacts, list[Page]]:
        """Extract a previously classified email application from its original text."""
        self.scanner.scan(content)
        try:
            source = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProviderError("INVALID_DOCUMENT") from exc
        if not source.strip():
            raise ProviderError("EMPTY_DOCUMENT")
        if len(source) > MAX_TEXT_CHARS:
            raise ProviderError("EXTRACTED_TEXT_TOO_LARGE")
        return self.extract([DocumentPage(number=1, text=source)], "cv", email_profile=True)

    def read(
        self, content: bytes, mime_type: str, kind: DocumentKind
    ) -> tuple[DocumentFacts, list[Page]]:
        with observe("phase2.document", document_type=kind, file_type=mime_type) as observation:
            with observe("phase2.validate_and_render") as rendering:
                visible = self.visible_pages(content, mime_type)
                annotate(rendering, page_count=len(visible))
            facts, pages = self.extract(visible, kind)
            annotate(
                observation,
                page_count=len(pages),
                image_pages=sum(bool(page.image) for page in visible),
            )
            return facts, pages

    def visible_pages(self, content: bytes, mime_type: str) -> list[DocumentPage]:
        if not content:
            raise ProviderError("EMPTY_DOCUMENT")
        if mime_type not in {PDF, DOCX}:
            raise ProviderError("UNSUPPORTED_FILE")
        self.scanner.scan(content)
        if mime_type == DOCX:
            _check_docx(content)
        validate_file(content, mime_type)
        if mime_type == DOCX:
            content = self.converter.convert(content, mime_type)
            self.scanner.scan(content)
        visible = render_pages(
            prepare_pdf(content, self.scanner), PDF, max_pages=MAX_DOCUMENT_PAGES
        )
        if any(page.hidden_content for page in visible):
            raise ProviderError("HIDDEN_DOCUMENT_CONTENT")
        if not any(page.text or page.image for page in visible):
            raise ProviderError("EMPTY_DOCUMENT")
        if sum(len(page.text) for page in visible) > MAX_TEXT_CHARS:
            raise ProviderError("EXTRACTED_TEXT_TOO_LARGE")
        return visible

    def extract(
        self, visible: list[DocumentPage], kind: DocumentKind, *, email_profile: bool = False
    ) -> tuple[DocumentFacts, list[Page]]:
        with observe(
            "phase2.screen_document",
            as_type="guardrail",
            input_fields={"document_type": kind, "pages": len(visible)},
        ) as screening:
            # Mail intake already classifies the purpose of the body, including sparse applications.
            guard = (
                self.sarvam.guard_window(visible, kind, classify=False)
                if email_profile
                else self.sarvam.guard(visible, kind)
            )
            annotate(screening, output={"decision": guard or "pass"})
        if guard:
            raise ProviderError(guard)
        pages = SarvamPageExtractor(self.sarvam).transcripts(visible)
        facts = self.sarvam.generate(
            DocumentFacts,
            prompt("document-facts-v1.txt"),
            [
                data_part(
                    {
                        "kind": kind,
                        "pages": [page.model_dump() for page in pages],
                        **({"source": "email_application"} if email_profile else {}),
                    }
                )
            ],
            max_tokens=16_384,
        )
        source = {page.number: normalized(page.text) for page in pages}
        citations = [item.evidence for item in facts.employment]
        citations.extend(item.evidence for item in facts.projects)
        for citation in citations:
            quote = normalized(citation.quote)
            if not quote or quote not in source.get(citation.page, ""):
                raise ProviderError("UNSUPPORTED_EXTRACTION_EVIDENCE", retryable=True)
        if kind == "cv":
            # Location must be present in the visible source; it is directory metadata.
            facts = facts.model_copy(
                update={
                    field: value
                    if value
                    and normalized(value)
                    and any(normalized(value) in page for page in source.values())
                    else None
                    for field, value in (
                        ("current_city", facts.current_city),
                        ("current_state", facts.current_state),
                    )
                }
            )
            facts = recover_employment_dates(
                facts, {page.number: page.text for page in pages if page.number is not None}
            )
        return facts, pages
