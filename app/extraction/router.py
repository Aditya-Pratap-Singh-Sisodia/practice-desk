"""Top-level document extraction router.
Inspects each PDF page individually so mixed-format packets (digital cover + scanned handwritten
page) automatically route digital pages to Tier 1 (PyMuPDF) and scan/image pages to Tier 2 (Vision)."""
from __future__ import annotations

import logging
from typing import Any

import fitz

from ..config import get_settings
from ..worker.pipeline import PermanentExtractionError
from .digital import extract_digital_page
from .invoice_parser import build_structured_extraction
from .vision import extract_vision_pdf_page, extract_vision_raw_image

log = logging.getLogger("practice_desk.router")

DIGITAL_MIN_CHARS = 40


def _page_needs_vision(page: fitz.Page) -> bool:
    txt = (page.get_text("text") or "").strip()
    if len(txt) < DIGITAL_MIN_CHARS:
        return True
    # Also detect a full-page raster scan that merely carries a tiny digital footer/stamp
    imgs = page.get_images(full=True)
    if imgs and len(txt) < 120:
        return True
    return False


def extract_document(
    *,
    raw_bytes: bytes,
    filename: str,
    content_type: str,
    document_id: str,
    allow_ocr_fallback: bool = False,
) -> dict[str, Any]:
    s = get_settings()
    pages: list[dict[str, Any]] = []
    routes_used: list[str] = []

    if content_type == "application/pdf":
        try:
            doc = fitz.open(stream=raw_bytes, filetype="pdf")
        except Exception as exc:
            raise PermanentExtractionError(
                "CORRUPTED_PDF",
                f"PDF file '{filename}' is damaged or unreadable: {exc}",
            ) from exc

        try:
            if doc.is_encrypted:
                raise PermanentExtractionError(
                    "ENCRYPTED_PDF",
                    f"PDF file '{filename}' is password-protected; unlock it before uploading.",
                )
            if doc.page_count == 0:
                raise PermanentExtractionError("EMPTY_PDF", f"PDF file '{filename}' has zero pages.")
            if doc.page_count > s.max_pdf_pages:
                raise PermanentExtractionError(
                    "PAGE_LIMIT_EXCEEDED",
                    f"PDF file '{filename}' has {doc.page_count} pages (limit is {s.max_pdf_pages}).",
                )

            for idx in range(doc.page_count):
                page = doc[idx]
                if _page_needs_vision(page):
                    pg_data = extract_vision_pdf_page(doc, idx, allow_ocr_fallback=allow_ocr_fallback)
                else:
                    pg_data = extract_digital_page(raw_bytes, doc, idx)
                pages.append(pg_data)
                routes_used.append(pg_data["route"])
        finally:
            doc.close()
    elif content_type in ("image/png", "image/jpeg"):
        try:
            pg_data = extract_vision_raw_image(raw_bytes, allow_ocr_fallback=allow_ocr_fallback)
        except PermanentExtractionError:
            raise
        except Exception as exc:
            # Distinguishing corrupt image from transient API error: PIL errors are permanent
            from ..llm import TransientLLMError

            if isinstance(exc, TransientLLMError):
                raise
            raise PermanentExtractionError(
                "CORRUPTED_IMAGE",
                f"Image file '{filename}' could not be decoded: {exc}",
            ) from exc
        pages.append(pg_data)
        routes_used.append(pg_data["route"])
    else:
        raise PermanentExtractionError("UNSUPPORTED_TYPE", f"Unsupported content type: {content_type}")

    doc_type, extraction, warnings = build_structured_extraction(pages, document_id)

    route_summary = sorted(set(routes_used))
    return {
        "doc_type": doc_type,
        "pages": pages,
        "extraction": extraction,
        "warnings": warnings,
        "processing_meta": {
            "routes_used": route_summary,
            "digital_pages": sum(1 for r in routes_used if r == "digital"),
            "vision_pages": sum(1 for r in routes_used if r == "vision"),
            "fallback_pages": sum(1 for r in routes_used if r == "ocr_fallback"),
        },
    }
