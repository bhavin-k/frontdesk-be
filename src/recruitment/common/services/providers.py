from dataclasses import dataclass

from recruitment.common.models.providers import DocumentConverter, MalwareScanner
from recruitment.common.services.provider_fakes import FakeScanner
from recruitment.core.config import Settings
from recruitment.modules.document_processing.adapters.conversion import (
    FakeDocumentConverter,
    GotenbergConverter,
)
from recruitment.modules.document_processing.adapters.documents import ClamAVScanner


@dataclass
class Providers:
    scanner: MalwareScanner
    converter: DocumentConverter

    @classmethod
    def from_settings(cls, settings: Settings) -> "Providers":
        if settings.provider_mode == "fake":
            return cls(FakeScanner(), FakeDocumentConverter())
        return cls(
            ClamAVScanner(settings.clamav_host, settings.clamav_port),
            GotenbergConverter(
                settings.document_converter_url, settings.document_conversion_timeout_seconds
            ),
        )
