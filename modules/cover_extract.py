"""Dedicated book cover detection and rendering, decoupled from interior figure extraction."""
from __future__ import annotations

import ctypes
import gc
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image

# @start PDF-COVER
COVER_IMAGE_AREA_RATIO = 0.45
COVER_TOTAL_IMAGE_RATIO = 0.50
COVER_SPARSE_MAX_WORDS = 80
COVER_GRAPHIC_INK_RATIO = 0.18
COVER_BLANK_INK_RATIO = 0.01


def _page_ink_ratio(page: pdfium.PdfPage, target_w: int = 120) -> float:
    w, _ = page.get_size()
    scale = max(0.1, target_w / max(1.0, w))
    bmp = page.render(scale=scale)
    try:
        gray = bmp.to_pil().convert("L")
        hist = gray.histogram()
        total = max(1, sum(hist))
        return sum(hist[:240]) / total
    finally:
        bmp = None


def _is_cover_page(page: pdfium.PdfPage, explicit: bool) -> bool:
    if explicit:
        return True
    w, h = page.get_size()
    page_area = max(1.0, w * h)

    max_img_ratio = 0.0
    sum_img_ratio = 0.0
    n_obj = pdfium_c.FPDFPage_CountObjects(page)
    for oi in range(n_obj):
        obj = pdfium_c.FPDFPage_GetObject(page, oi)
        if pdfium_c.FPDFPageObj_GetType(obj) == 3:
            lf, bt, rt, tp = ctypes.c_float(), ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
            if pdfium_c.FPDFPageObj_GetBounds(obj, ctypes.byref(lf), ctypes.byref(bt), ctypes.byref(rt), ctypes.byref(tp)):
                ratio = max(0.0, (rt.value - lf.value) * (tp.value - bt.value)) / page_area
                max_img_ratio = max(max_img_ratio, ratio)
                sum_img_ratio += ratio

    if max_img_ratio >= COVER_IMAGE_AREA_RATIO or sum_img_ratio >= COVER_TOTAL_IMAGE_RATIO:
        return True

    tp = page.get_textpage()
    try:
        nc = tp.count_chars()
        txt = tp.get_text_range(0, nc) if nc > 0 else ""
    finally:
        tp = None

    words = [tok for tok in txt.split() if any(c.isalnum() for c in tok)]
    if not words:
        return _page_ink_ratio(page) >= COVER_BLANK_INK_RATIO
    if len(words) <= COVER_SPARSE_MAX_WORDS:
        return _page_ink_ratio(page) >= COVER_GRAPHIC_INK_RATIO
    return False


def extract_book_cover(
    pdf_path: Path | str,
    work_dir: Path,
    *,
    cover_page: int | None = None,
    no_cover: bool = False,
    max_width: int = 800,
    dpi: int = 180,
) -> tuple[str | None, int | None]:
    """Detect and render the book cover independently of interior page figure extraction.

    Returns `(rel_path, consumed_page_index)` (e.g. `("images/cover.jpg", 0)`) or `(None, None)`.
    """
    if no_cover:
        return None, None

    pdf = pdfium.PdfDocument(str(Path(pdf_path).resolve()))
    try:
        n_pages = len(pdf)
        if n_pages == 0:
            return None, None
        explicit = cover_page is not None
        idx = cover_page if cover_page is not None else 0
        if not (0 <= idx < n_pages):
            return None, None

        page = pdf[idx]
        try:
            if not _is_cover_page(page, explicit=explicit):
                return None, None
            bmp = page.render(scale=dpi / 72.0)
            try:
                im = bmp.to_pil().convert("RGB")
            finally:
                bmp = None
        finally:
            page = None

        if im.width > max_width:
            new_h = max(1, int(round(im.height * (max_width / float(im.width)))))
            im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)

        out_path = Path(work_dir) / "images" / "cover.jpg"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Baseline JPEG (progressive=False) for full-res ESP32-S3 hardware decoding
        im.save(out_path, format="JPEG", quality=88, optimize=True, progressive=False)
        return "images/cover.jpg", idx
    finally:
        pdf.close()
        gc.collect()
# @end PDF-COVER
