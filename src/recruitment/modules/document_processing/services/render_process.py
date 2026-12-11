"""Render untrusted pages in a bounded subprocess without provider credentials."""

import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from recruitment.common.models.database import Row
from recruitment.core.errors import ProviderError
from recruitment.modules.document_processing.schemas.documents import DocumentPage
from recruitment.modules.document_processing.services.preview_render import preview_page
from recruitment.modules.document_processing.services.visibility import visible_pages

RENDER_TIMEOUT_SECONDS = 45
MODULE = "recruitment.modules.document_processing.services.render_process"


def render_pages(content: bytes, mime_type: str, *, max_pages: int) -> list[DocumentPage]:
    payload = _run_renderer(content, [mime_type, str(max_pages)])
    try:
        return [DocumentPage(**entry) for entry in payload["pages"]]
    except (KeyError, TypeError, ValueError):
        raise ProviderError("DOCUMENT_RENDER_FAILED") from None


def render_preview(content: bytes, number: int) -> Row:
    return _run_renderer(content, ["preview", str(number)])


def _run_renderer(content: bytes, args: list[str]) -> Row:
    environment = {
        key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ
    }
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[4])
    environment["PYTHONUTF8"] = "1"
    try:
        process = subprocess.run(
            [sys.executable, "-m", MODULE, *args],
            input=content,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=environment,
            timeout=RENDER_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProviderError("DOCUMENT_RENDER_TIMEOUT") from None
    except OSError:
        raise ProviderError("DOCUMENT_RENDER_UNAVAILABLE", retryable=True) from None
    if process.returncode:
        raise ProviderError("DOCUMENT_RENDER_FAILED")
    try:
        payload = json.loads(process.stdout)
        if not isinstance(payload, dict):
            raise TypeError("Expected a render object")
        if "error" in payload:
            raise ProviderError(payload["error"])
        return payload
    except (KeyError, TypeError, ValueError):
        raise ProviderError("DOCUMENT_RENDER_FAILED") from None


def main() -> None:
    result: dict[str, object]
    try:
        content, mode, requested = sys.stdin.buffer.read(), sys.argv[1], int(sys.argv[2])
        if mode == "preview":
            result = preview_page(content, requested)
        else:
            result = {
                "pages": [
                    asdict(page) for page in visible_pages(content, mode, max_pages=requested)
                ]
            }
    except ProviderError as error:
        result = {"error": error.code}
    sys.stdout.write(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
