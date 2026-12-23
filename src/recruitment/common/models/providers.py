from typing import Protocol


class DocumentConverter(Protocol):
    version: str

    def convert(self, content: bytes, mime_type: str) -> bytes: ...


class MalwareScanner(Protocol):
    def scan(self, content: bytes) -> None: ...
