from collections.abc import Callable
from typing import cast

from PIL import Image

from recruitment.common.models.database import Row
from recruitment.core.errors import ProviderError
from recruitment.modules.document_processing.schemas.documents import MAX_DOCUMENT_PAGES
from recruitment.modules.document_processing.services.visibility import (
    MAX_RENDER_SIDE,
    _pdf_page,
    image_part,
    make_matrix,
    make_rect,
    open_pdf,
)

MAX_WORDS = 8_000
type Word = tuple[float, float, float, float, str, int, int, int]


def preview_page(content: bytes, number: int) -> Row:
    try:
        with open_pdf(stream=content, filetype="pdf") as document:
            if not 1 <= number <= document.page_count <= MAX_DOCUMENT_PAGES:
                raise ProviderError("DOCUMENT_PAGE_LIMIT")
            page = document[number - 1]
            verified = _pdf_page(page)
            if verified.hidden_content:
                raise ProviderError("HIDDEN_DOCUMENT_CONTENT")
            scale = min(2.0, MAX_RENDER_SIDE / max(page.rect.width, page.rect.height))
            pixmap = page.get_pixmap(matrix=make_matrix(scale, scale), alpha=False, annots=False)
            image = verified.image or image_part(
                Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
            )
            words = cast(Callable[..., list[Word]], page.get_text)("words", sort=True)
            boxes = []
            if verified.text and len(words) <= MAX_WORDS:
                for x0, y0, x1, y1, word, *_ in words:
                    rect = make_rect((x0, y0, x1, y1))
                    if page.rotation:
                        rect = rect * page.rotation_matrix
                    rect = rect & page.rect
                    if rect.is_empty:
                        continue
                    boxes.append(
                        {
                            "text": word,
                            "x": (rect.x0 - page.rect.x0) / page.rect.width,
                            "y": (rect.y0 - page.rect.y0) / page.rect.height,
                            "width": rect.width / page.rect.width,
                            "height": rect.height / page.rect.height,
                        }
                    )
            return {"image": image, "words": boxes, "width": pixmap.width, "height": pixmap.height}
    except (ValueError, RuntimeError, OSError, ZeroDivisionError) as exc:
        raise ProviderError("DOCUMENT_RENDER_FAILED") from exc
