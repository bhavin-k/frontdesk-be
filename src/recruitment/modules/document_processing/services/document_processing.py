"""Prepare already scanned originals for extraction and external OCR."""

from recruitment.common.models.providers import MalwareScanner
from recruitment.modules.document_processing.adapters.pdf_safety import processing_pdf


def prepare_pdf(content: bytes, scanner: MalwareScanner) -> bytes:
    prepared = processing_pdf(content)
    if prepared is not content:
        scanner.scan(prepared)
    return prepared
