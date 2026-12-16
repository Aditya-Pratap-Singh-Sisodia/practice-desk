"""On-demand page rasterization (with bounded LRU cache) and safe image decoding.
Original files stay in `document_blobs` (Postgres bytea in prototype; S3 in HLD)."""
from __future__ import annotations

import io
import threading
from collections import OrderedDict

import fitz
from PIL import Image, ImageOps

from .config import get_settings

# Guard against decompression-bomb images.
Image.MAX_IMAGE_PIXELS = get_settings().max_image_pixels


class _PageRenderCache:
    def __init__(self, max_items: int = 80) -> None:
        self._max = max_items
        self._data: OrderedDict[tuple[str, int, int, int], bytes] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, int, int, int]) -> bytes | None:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def put(self, key: tuple[str, int, int, int], val: bytes) -> None:
        with self._lock:
            self._data[key] = val
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)


_render_cache = _PageRenderCache()


def rotate_pil_cw(img: Image.Image, degrees_cw: int) -> Image.Image:
    """Rotate image clockwise by 0/90/180/270 degrees."""
    deg = degrees_cw % 360
    if deg == 0:
        return img
    # PIL.Image.rotate rotates counter-clockwise -> negate for clockwise.
    return img.rotate(-deg, expand=True)


def open_image_safe(raw: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(raw))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    elif img.mode == "L":
        img = img.convert("RGB")
    return img


def render_page_png(
    *,
    cache_id: str,
    raw_bytes: bytes,
    content_type: str,
    page_number: int,
    rotation_applied: int = 0,
    dpi: int = 150,
) -> bytes:
    """Render a 1-based page as PNG bytes matching the coordinate frame used by stored bboxes."""
    key = (cache_id, page_number, rotation_applied % 360, dpi)
    cached = _render_cache.get(key)
    if cached is not None:
        return cached

    if content_type == "application/pdf":
        doc = fitz.open(stream=raw_bytes, filetype="pdf")
        try:
            if page_number < 1 or page_number > doc.page_count:
                raise IndexError(f"Page {page_number} out of range (1..{doc.page_count})")
            page = doc[page_number - 1]
            pix = page.get_pixmap(dpi=dpi)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        finally:
            doc.close()
    else:
        if page_number != 1:
            raise IndexError("Images only have page 1")
        img = open_image_safe(raw_bytes)

    if rotation_applied % 360 != 0:
        img = rotate_pil_cw(img, rotation_applied)

    # Cap viewer width so network responses stay crisp & fast.
    if img.width > 1600:
        ratio = 1600 / img.width
        img = img.resize((1600, max(1, int(img.height * ratio))), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()
    _render_cache.put(key, png_bytes)
    return png_bytes
