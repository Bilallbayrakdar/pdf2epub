"""Classify PDF text-layer fidelity and extract per-page 2D geometry."""
from __future__ import annotations

import ctypes
import gc
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Literal

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from modules.pdf_layout import _extract_visual_segments, _spurious_gen_spaces, decode_pdf_text, extract_book_layout

# @start PDF-IR-CLASS
ZERO_TEXT_MIN_CHARS = 40
ZERO_TEXT_THRESHOLD = 0.20
CORRUPT_WORD_THRESHOLD = 0.04
WIDE_GLYPH_THRESHOLD = 0.025
SUP_HEIGHT_RATIO = 0.80
SUP_BASELINE_SHIFT = 0.16
SHORT_LINE_WIDTH_RATIO = 0.72
MIN_FIGURE_PT = 100.0

_BAD_WORD_RE = re.compile(
    r"[\ufffd\ue000-\uf8ff]"
    r"|[A-Za-zÇĞİÖŞÜçğıöşü][:;?<>_\\*/]|(?:[:;?<>_\\*]|//|1/)[A-Za-zÇĞİÖŞÜçğıöşü]"
    r"|[A-Za-zÇĞİÖŞÜçğıöşü]\d[A-Za-zÇĞİÖŞÜçğıöşü]|\d[A-Za-zÇĞİÖŞÜçğıöşü]{2,}"
    r"|[a-zçğıöşü][A-ZÇĞİÖŞÜ]"
)
_VOWELS = frozenset("aeıioöuüAEIİOÖUÜâîûÂÎÛ")
_VALID_CLUSTERS = ("skh", "khr", "str", "ntr", "mph", "lkh", "rkh", "sthm", "mps", "türk", "kh", "ph", "th", "ps", "ks", "rk", "rt", "st", "nt", "nd", "nk")
_ROMAN_RE = re.compile(r"^[IVXLCDM]+$")
_SUP_MARKER_CHARS = frozenset("0123456789*†‡§")
_LEFT_COUNTER_STRIP_RE = re.compile(r"^\s*\d{1,4}\s+")


@dataclass(frozen=True)
class PdfClassification:
    mode: Literal["clean_digital", "needs_ocr"]
    zero_text_ratio: float
    corrupt_word_ratio: float
    wide_glyph_ratio: float
    sampled_pages: int


@dataclass(frozen=True)
class StyledSpan:
    text: str
    italic: bool = False
    bold: bool = False
    sup: bool = False


@dataclass(frozen=True)
class SupAnchor:
    marker: str
    prev_word: str
    line_idx: int


@dataclass(frozen=True)
class VisualLine:
    bbox: tuple[float, float, float, float]
    text: str
    spans: tuple[StyledSpan, ...]
    margin_counter: int | None
    gap_below: float


@dataclass(frozen=True)
class FigureBox:
    page_index: int
    bbox: tuple[float, float, float, float]


@dataclass(frozen=True)
class PageGeom:
    page_index: int
    width: float
    height: float
    lines: tuple[VisualLine, ...]
    footnote_rule_y: float
    is_cont_footnote: bool
    is_verse_page: bool
    sup_anchors: tuple[SupAnchor, ...]
    figures: tuple[FigureBox, ...]


def _is_anomalous_word(word: str) -> bool:
    core = word.strip(".,;:!?…\"'“”‘’()[]{}«»—–-")
    if not core:
        return False
    if _BAD_WORD_RE.search(core):
        return True
    letters = "".join(c for c in core if c.isalpha())
    if len(letters) < 3 or _ROMAN_RE.match(letters):
        return False
    low = letters.replace("İ", "i").replace("I", "ı").lower()
    if not any(c in _VOWELS for c in low):
        return True
    if re.search(r"[bcçdfgğhjklmnprsştvyz]{4}", low) and not any(k in low for k in _VALID_CLUSTERS):
        return True
    return bool(re.search(r"(?:[bcçdfgğhjklmnprsştvyz]ll|mş|dğ|kğ|rşl)", low) and "şimş" not in low and "komş" not in low)


def _font_flags(tp: pdfium.PdfTextPage, idx: int, buf: ctypes.Array) -> tuple[bool, bool]:
    buf[0] = b"\x00"
    pdfium_c.FPDFText_GetFontInfo(tp, idx, buf, 128, None)
    name = buf.value.decode("latin1", "ignore").lower()
    return ("ital" in name or "obliq" in name), ("bold" in name or "black" in name or "demi" in name)


def classify_pdf(
    pdf_path: Path | str,
    force_ocr: bool = False,
    no_ocr: bool = False,
) -> PdfClassification:
    """Classify a PDF as clean_digital or needs_ocr from sampled text/charbox fidelity."""
    if force_ocr:
        return PdfClassification("needs_ocr", 0.0, 0.0, 0.0, 0)
    if no_ocr:
        return PdfClassification("clean_digital", 0.0, 0.0, 0.0, 0)

    pdf = pdfium.PdfDocument(str(Path(pdf_path).resolve()))
    try:
        n_pages = len(pdf)
        if n_pages == 0:
            return PdfClassification("needs_ocr", 1.0, 0.0, 0.0, 0)
        lo = int(0.10 * n_pages) if n_pages > 24 else 0
        hi = max(lo + 1, int(0.95 * n_pages)) if n_pages > 24 else n_pages
        step = max(1, (hi - lo) // 24)
        sample_idxs = list(range(lo, hi, step))[:24]

        zero_pages = 0
        total_words = 0
        bad_words = 0
        char_widths: dict[str, list[float]] = defaultdict(list)

        for pi in sample_idxs:
            page = tp = None
            try:
                page = pdf[pi]
                tp = page.get_textpage()
                nc = tp.count_chars()
                txt = tp.get_text_range(0, nc) if nc > 0 else ""
                if len(re.sub(r"\s+", "", txt)) < ZERO_TEXT_MIN_CHARS:
                    zero_pages += 1
                    continue
                for tok in txt.split():
                    if any(c.isalpha() for c in tok):
                        total_words += 1
                        if _is_anomalous_word(tok):
                            bad_words += 1
                for ci, ch in enumerate(txt):
                    if ch.isalpha():
                        tb = tp.get_charbox(ci, loose=False)
                        lb = tp.get_charbox(ci, loose=True)
                        lh = lb[3] - lb[1]
                        if lh > 4.0 and tb[2] > tb[0]:
                            char_widths[ch].append((tb[2] - tb[0]) / lh)
            finally:
                tp = page = None

        med_w = {ch: median(vs) for ch, vs in char_widths.items() if len(vs) >= 8}
        total_measured = sum(len(vs) for ch, vs in char_widths.items() if ch in med_w)
        wide_cnt = sum(
            1
            for ch, vs in char_widths.items()
            if ch in med_w
            for w in vs
            if w > max(med_w[ch] * 1.35, med_w[ch] + 0.12)
        )

        n_samp = max(1, len(sample_idxs))
        zero_ratio = zero_pages / n_samp
        corrupt_ratio = bad_words / max(1, total_words)
        wide_ratio = wide_cnt / max(1, total_measured)
        needs_ocr = (
            zero_ratio >= ZERO_TEXT_THRESHOLD
            or corrupt_ratio >= CORRUPT_WORD_THRESHOLD
            or wide_ratio >= WIDE_GLYPH_THRESHOLD
        )
        return PdfClassification(
            mode="needs_ocr" if needs_ocr else "clean_digital",
            zero_text_ratio=round(zero_ratio, 4),
            corrupt_word_ratio=round(corrupt_ratio, 4),
            wide_glyph_ratio=round(wide_ratio, 4),
            sampled_pages=len(sample_idxs),
        )
    finally:
        gc.collect()
        pdf.close()


def _bbox_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    aa = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    ba = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (aa + ba - inter)


def _dedupe_figures(figs: list[FigureBox], iou_thresh: float = 0.70) -> list[FigureBox]:
    """Drop duplicate/stacked MRC image layers sharing the same bounding box."""
    kept: list[FigureBox] = []
    for fb in figs:
        if not any(_bbox_iou(fb.bbox, k.bbox) >= iou_thresh for k in kept):
            kept.append(fb)
    return kept


def _extract_mrc_gap_figures(
    page_index: int, w: float, h: float, vlines: list[VisualLine], min_gap_pt: float = 85.0
) -> list[FigureBox]:
    """Find non-text vertical bands on MRC-scanned pages where inline illustrations live."""
    pad = 4.0
    margin_x = w * 0.04
    margin_top = h * 0.04
    margin_bot = h * 0.05
    bands: list[tuple[float, float]] = []
    # Ignore stray OCR speck lines inside full-page illustrations (e.g. 'r', 'I .i')
    real_lines = [vl for vl in vlines if sum(ch.isalnum() for ch in vl.text) >= 5]
    if not real_lines or sum(len(vl.text.strip()) for vl in real_lines) < 12:
        return [FigureBox(page_index, (margin_x, margin_bot, w - margin_x, h - margin_top))]
    # Sort lines top-to-bottom (PDF Y descending)
    ordered = sorted(real_lines, key=lambda vl: -vl.bbox[3])
    # Top band above first text line
    y_top_lo = ordered[0].bbox[3] + pad
    y_top_hi = h - margin_top
    if y_top_hi - y_top_lo >= min_gap_pt:
        bands.append((y_top_lo, y_top_hi))
    # Middle bands between consecutive text lines
    for i in range(len(ordered) - 1):
        y_hi = ordered[i].bbox[1] - pad
        y_lo = ordered[i + 1].bbox[3] + pad
        if y_hi - y_lo >= min_gap_pt:
            bands.append((y_lo, y_hi))
    # Bottom band below last text line
    y_bot_hi = ordered[-1].bbox[1] - pad
    y_bot_lo = margin_bot
    if y_bot_hi - y_bot_lo >= min_gap_pt:
        bands.append((y_bot_lo, y_bot_hi))
    return [FigureBox(page_index, (margin_x, lo, w - margin_x, hi)) for lo, hi in bands]


def extract_page_geoms(
    pdf_path: Path | str,
    page_indices: list[int] | None = None,
    profile: object | None = None,
    on_progress: object | None = None,
) -> dict[int, PageGeom]:
    """Extract per-page 2D visual lines, styles, margin counters, superscripts, footnote rules, and figures."""
    resolved = str(Path(pdf_path).resolve())
    layout = profile if profile is not None else extract_book_layout(resolved)
    osf_digits = bool(getattr(layout, "has_macroman_osf_digits", False))
    fn_by_page = {z.page_index: z for z in layout.footnote_zones} if layout else {}
    mc_by_page: dict[int, list[tuple[float, int, str]]] = defaultdict(list)
    if layout:
        for mc in layout.verse_margin_counters:
            mc_by_page[mc.page_index].append((mc.y_mid, mc.value, mc.side))

    pdf = pdfium.PdfDocument(resolved)
    buf = ctypes.create_string_buffer(128)
    result: dict[int, PageGeom] = {}
    try:
        targets = page_indices if page_indices is not None else list(range(len(pdf)))
        for pi in targets:
            if not (0 <= pi < len(pdf)):
                continue
            page = tp = obj = None
            try:
                page = pdf[pi]
                w, h = page.get_size()
                fn_z = fn_by_page.get(pi)
                fn_rule_y = fn_z.rule_y if fn_z else 0.0
                is_cont_fn = fn_z.is_continuation if fn_z else False

                figures: list[FigureBox] = []
                for oi in range(pdfium_c.FPDFPage_CountObjects(page)):
                    obj = pdfium_c.FPDFPage_GetObject(page, oi)
                    if pdfium_c.FPDFPageObj_GetType(obj) == 3:
                        lf, bt, rt, tp_v = ctypes.c_float(), ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
                        if pdfium_c.FPDFPageObj_GetBounds(obj, ctypes.byref(lf), ctypes.byref(bt), ctypes.byref(rt), ctypes.byref(tp_v)):
                            if (rt.value - lf.value) >= MIN_FIGURE_PT and (tp_v.value - bt.value) >= MIN_FIGURE_PT:
                                figures.append(FigureBox(pi, (lf.value, bt.value, rt.value, tp_v.value)))
                    obj = None

                figures = _dedupe_figures(figures)
                page_area = max(1.0, w * h)
                has_full_bg = any(
                    ((fb.bbox[2] - fb.bbox[0]) * (fb.bbox[3] - fb.bbox[1])) / page_area >= 0.78
                    for fb in figures
                )

                tp = page.get_textpage()
                nc = tp.count_chars()
                full_txt = tp.get_text_range(0, nc) if nc > 0 else ""
                if not full_txt.strip():
                    result[pi] = PageGeom(pi, w, h, (), fn_rule_y, is_cont_fn, False, (), tuple(figures))
                    continue

                segs = _extract_visual_segments(tp, full_txt, osf_digits=osf_digits)
                page_mcs = list(mc_by_page.get(pi, ()))
                used_mc: set[int] = set()
                vlines: list[VisualLine] = []
                sup_anchors: list[SupAnchor] = []
                body_widths: list[float] = []

                for si, (x0, y0, x1, y1, stxt, a_ci, b_ci) in enumerate(segs):
                    ym = 0.5 * (y0 + y1)
                    gap_below = (y0 - segs[si + 1][3]) if si + 1 < len(segs) else 0.0

                    # Skip standalone margin-counter tokens matched to another line
                    if re.fullmatch(r"\d{1,4}", stxt) and any(abs(ym - m_y) <= 6.0 for m_y, _, _ in page_mcs):
                        if x0 >= w * 0.70 or x1 <= w * 0.16:
                            continue

                    # Match margin verse counter by y_mid
                    matched_mc: int | None = None
                    matched_side = ""
                    for m_i, (m_y, m_val, m_side) in enumerate(page_mcs):
                        if m_i not in used_mc and abs(ym - m_y) <= 6.0:
                            matched_mc = m_val
                            matched_side = m_side
                            used_mc.add(m_i)
                            break

                    line_txt = stxt
                    if matched_mc is not None and matched_side == "left":
                        m_lead = _LEFT_COUNTER_STRIP_RE.match(line_txt)
                        if m_lead and m_lead.group(0).strip() == str(matched_mc):
                            line_txt = line_txt[m_lead.end():].strip()

                    # Compute line median height/baseline for superscript detection
                    heights: list[float] = []
                    y0s: list[float] = []
                    for ci in range(a_ci, b_ci):
                        if full_txt[ci].isalpha():
                            cb = tp.get_charbox(ci, loose=False)
                            if cb[3] > cb[1]:
                                heights.append(cb[3] - cb[1])
                                y0s.append(cb[1])
                    med_h = median(heights) if len(heights) >= 3 else 0.0
                    med_y0 = median(y0s) if len(y0s) >= 3 else 0.0

                    spans: list[StyledSpan] = []
                    cur_chars: list[str] = []
                    cur_style: tuple[bool, bool, bool] | None = None
                    prev_word_chars: list[str] = []
                    cur_sup_chars: list[str] = []
                    sup_prev_word = ""

                    drop_sp = _spurious_gen_spaces(tp, full_txt, a_ci, b_ci)
                    for ci in range(a_ci, b_ci):
                        if ci in drop_sp:
                            continue
                        ch = full_txt[ci]
                        if ch in ("\r", "\n"):
                            continue
                        if ch in ("\ufffe", "\x02", "\u00ad"):
                            ch = "-"
                        elif ch == "\u00a0":
                            ch = " "
                        is_it, is_bd = (False, False) if ch.isspace() else _font_flags(tp, ci, buf)
                        is_sup = False
                        if med_h > 0 and ch in _SUP_MARKER_CHARS:
                            cb = tp.get_charbox(ci, loose=False)
                            ch_h = cb[3] - cb[1]
                            if ch_h > 0 and (ch_h < SUP_HEIGHT_RATIO * med_h or cb[1] > med_y0 + SUP_BASELINE_SHIFT * med_h):
                                is_sup = True

                        if is_sup:
                            if not cur_sup_chars:
                                sup_prev_word = "".join(prev_word_chars).strip(".,;!?\"”'’)]")
                            cur_sup_chars.append(ch)
                        else:
                            if cur_sup_chars and sup_prev_word:
                                sup_anchors.append(SupAnchor("".join(cur_sup_chars), sup_prev_word, len(vlines)))
                                cur_sup_chars = []
                            if ch.isspace():
                                if prev_word_chars:
                                    prev_word_chars = []
                            elif ch.isalpha() or ch in "'’-":
                                prev_word_chars.append(ch)

                        style = (is_it, is_bd, is_sup)
                        if cur_style is None:
                            cur_style = style
                            cur_chars = [ch]
                        elif style == cur_style or ch.isspace() and not is_sup and not cur_style[2]:
                            cur_chars.append(ch)
                        else:
                            spans.append(StyledSpan("".join(cur_chars), *cur_style))
                            cur_style = style
                            cur_chars = [ch]

                    if cur_sup_chars and sup_prev_word:
                        sup_anchors.append(SupAnchor("".join(cur_sup_chars), sup_prev_word, len(vlines)))
                    if cur_chars and cur_style is not None:
                        spans.append(StyledSpan("".join(cur_chars), *cur_style))
                    spans = [
                        StyledSpan(decode_pdf_text(sp.text, osf_digits=osf_digits), sp.italic, sp.bold, sp.sup)
                        for sp in spans
                    ]
                    if matched_mc is not None and matched_side == "left" and spans:
                        # Strip the matched left-margin verse counter from leading spans so it isn't duplicated
                        mc_str = str(matched_mc)
                        joined_sp = "".join(sp.text for sp in spans)
                        m_sp = _LEFT_COUNTER_STRIP_RE.match(joined_sp)
                        if m_sp and m_sp.group(0).strip() == mc_str:
                            cut = m_sp.end()
                            trimmed: list[StyledSpan] = []
                            for sp in spans:
                                if cut >= len(sp.text):
                                    cut -= len(sp.text)
                                    continue
                                if cut > 0:
                                    sp = StyledSpan(sp.text[cut:], sp.italic, sp.bold, sp.sup)
                                    cut = 0
                                if sp.text:
                                    trimmed.append(sp)
                            spans = trimmed
                    if line_txt.endswith("-") and spans and not spans[-1].text.rstrip().endswith("-"):
                        last_sp = spans[-1]
                        spans[-1] = StyledSpan(last_sp.text.rstrip() + "-", last_sp.italic, last_sp.bold, last_sp.sup)

                    if fn_rule_y == 0.0 or y0 >= fn_rule_y:
                        if 0.08 * h <= ym <= 0.89 * h:
                            body_widths.append(x1 - x0)

                    vlines.append(VisualLine((x0, y0, x1, y1), line_txt, tuple(spans), matched_mc, gap_below))

                mc_hits = sum(1 for vl in vlines if vl.margin_counter is not None)
                max_bw = max(body_widths, default=0.0)
                short_lines = sum(1 for bw in body_widths if max_bw > 80.0 and bw < SHORT_LINE_WIDTH_RATIO * max_bw)
                is_verse = (
                    mc_hits >= 2
                    or (mc_hits == 1 and len(body_widths) <= 10)
                    or (len(body_widths) >= 10 and short_lines >= 8 and short_lines / len(body_widths) >= 0.55)
                )

                # On MRC/scanned pages (full-page background raster + text layer), replace the
                # full-page raster bbox with clean non-text vertical bands so inline illustrations
                # are captured without surrounding text or white margins (text-only pages yield []).
                if has_full_bg and vlines:
                    sub_figs = [
                        fb for fb in figures
                        if ((fb.bbox[2] - fb.bbox[0]) * (fb.bbox[3] - fb.bbox[1])) / page_area < 0.78
                    ]
                    if sub_figs:
                        figures = sub_figs
                    else:
                        figures = _extract_mrc_gap_figures(pi, w, h, vlines)

                result[pi] = PageGeom(
                    page_index=pi,
                    width=w,
                    height=h,
                    lines=tuple(vlines),
                    footnote_rule_y=fn_rule_y,
                    is_cont_footnote=is_cont_fn,
                    is_verse_page=is_verse,
                    sup_anchors=tuple(sup_anchors),
                    figures=tuple(figures),
                )
            finally:
                obj = tp = page = None
                if on_progress is not None:
                    on_progress(1)  # type: ignore[operator]
        return result
    finally:
        gc.collect()
        pdf.close()
# @end PDF-IR-CLASS
