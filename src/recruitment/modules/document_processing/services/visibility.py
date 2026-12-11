"""Keep native text only when it agrees with the painted page."""

import base64
import io
import math
from collections.abc import Callable
from typing import Protocol, TypedDict, cast

import pymupdf
from PIL import Image, ImageOps

from recruitment.core.errors import ProviderError
from recruitment.modules.document_processing.adapters.documents import (
    IMAGE_FORMATS,
    MAX_IMAGE_PIXELS,
    PDF,
)
from recruitment.modules.document_processing.schemas.documents import (
    DocumentPage,
)

MAX_RENDER_SIDE = 1600
MIN_VISIBLE_CONTRAST = 20
MIN_CONTENT_PIXEL_COUNT = 40
type Bounds = tuple[float, float, float, float]


class TextSpan(TypedDict):
    chars: tuple[tuple[int, object, object, object], ...]
    bbox: Bounds
    opacity: float
    size: float
    type: int


class PdfOpen(Protocol):
    def __call__(self, *, stream: bytes, filetype: str) -> pymupdf.Document: ...


class NativeText(Protocol):
    def __call__(self, *, sort: bool) -> str: ...


make_matrix = cast(Callable[[float, float], pymupdf.Matrix], pymupdf.Matrix)
make_rect = cast(Callable[[Bounds], pymupdf.Rect], pymupdf.Rect)
open_pdf = cast(PdfOpen, pymupdf.open)


def image_part(image: Image.Image) -> str:
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    encoded = base64.b64encode(out.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _blank(image: Image.Image) -> bool:
    levels = image.convert("L").histogram()
    return sum(levels[:230]) < MIN_CONTENT_PIXEL_COUNT


def _invisible_fill(
    page: pymupdf.Page, image: Image.Image, scale: float, bounds: pymupdf.Rect
) -> bool:
    crop = image.crop(
        (
            round((bounds.x0 - page.rect.x0) * scale),
            round((bounds.y0 - page.rect.y0) * scale),
            round((bounds.x1 - page.rect.x0) * scale),
            round((bounds.y1 - page.rect.y0) * scale),
        )
    )
    if not crop.width or not crop.height:
        return False
    extrema = cast(tuple[tuple[int, int], ...], crop.getextrema())
    return all(high - low < MIN_VISIBLE_CONTRAST for low, high in extrema)


def _pdf_page(page: pymupdf.Page) -> DocumentPage:
    longest_side = max(page.rect.width, page.rect.height)
    if not math.isfinite(longest_side) or longest_side <= 0:
        raise ProviderError("INVALID_DOCUMENT")
    scale = min(2.0, MAX_RENDER_SIDE / longest_side)
    pixmap = page.get_pixmap(matrix=make_matrix(scale, scale), alpha=False, annots=False)
    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    native = cast(NativeText, page.get_text)(sort=True).strip()
    number = page.number + 1
    spans = cast(Callable[[], list[TextSpan]], page.get_texttrace)()
    image_info = cast(Callable[[], list[dict[str, object]]], page.get_image_info)()
    raster_content = any(
        abs(make_rect(cast(Bounds, item["bbox"]))) >= abs(page.rect) * 0.12 for item in image_info
    )
    if _blank(image):
        return DocumentPage(number, hidden_content=any(c.isalnum() for c in native))

    obscured = False
    uncertain = False
    for span in spans:
        if not any(chr(char[0]).isalnum() for char in span["chars"] if char[0] >= 0):
            continue
        bounds = make_rect(span["bbox"])
        if page.rotation:
            bounds = bounds * page.rotation_matrix
        bounds = bounds & page.rect
        if span["type"] == 3 and raster_content:
            uncertain = True
        elif (
            bounds.is_empty
            or span["opacity"] <= 0.05
            or span["type"] == 3
            or span["size"] >= 3
            and _invisible_fill(page, image, scale, bounds)
        ):
            obscured = True
        elif span["size"] < 3:
            uncertain = True
    if obscured:
        return DocumentPage(number, hidden_content=True)
    if raster_content or uncertain or not any(c.isalnum() for c in native):
        return DocumentPage(number, image=image_part(image), unverified_text=native)
    return DocumentPage(number, text=native)


def visible_pages(content: bytes, mime_type: str, *, max_pages: int) -> list[DocumentPage]:
    try:
        if mime_type == PDF:
            with open_pdf(stream=content, filetype="pdf") as document:
                if not 1 <= document.page_count <= max_pages:
                    raise ProviderError("DOCUMENT_PAGE_LIMIT")
                return [_pdf_page(page) for page in document]
        with Image.open(io.BytesIO(content), formats=[IMAGE_FORMATS[mime_type]]) as original:
            if original.width * original.height > MAX_IMAGE_PIXELS:
                raise ProviderError("DOCUMENT_PIXEL_LIMIT")
            source = ImageOps.exif_transpose(original).convert("RGBA")
            image = Image.new("RGB", source.size, "white")
            image.paste(source, mask=source.getchannel("A"))
            image.thumbnail((MAX_RENDER_SIDE, MAX_RENDER_SIDE))
            return [DocumentPage(1, image=None if _blank(image) else image_part(image))]
    except ProviderError:
        raise
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        raise ProviderError("DOCUMENT_RENDER_FAILED") from exc
