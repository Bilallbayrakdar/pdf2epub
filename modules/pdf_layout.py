"""Geometry-first 2D PDF layout profiler for footnotes, running headers, part dividers, chapters, and verse counters."""
from __future__ import annotations

import ctypes
import gc
import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

# @start PDF-MD-LAYOUT
_ANCHOR_TAG_RE = re.compile(r"\{:\s*#[-A-Za-z0-9_]+\s*\}")
_INLINE_NOISE_RE = re.compile(r"<[^>]+>|\[\^[^\]]+\]|[*_`·\\↓]+")
_ITALIC_IL_SLASH_RE = re.compile(r"(?<![A-Za-zÇĞİÖŞÜçğıöşü])[1iIlİı/]/(?=[A-Za-zÇĞİÖŞÜçğıöşü])")
_INNER_L_SLASH_RE = re.compile(r"(?<=[A-Za-zÇĞİÖŞÜçğıöşü])/(?=[A-Za-zÇĞİÖŞÜçğıöşü])")
_SLUG_TR = str.maketrans(
    {
        "ı": "i", "İ": "i", "I": "i", "1": "i", "0": "o",
        "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g", "ü": "u", "Ü": "u",
        "ö": "o", "Ö": "o", "ç": "c", "Ç": "c", "â": "a", "î": "i", "û": "u",
    }
)
_OCR_COUNTER_TR = str.maketrans(
    {"ı": "1", "I": "1", "l": "1", "o": "0", "O": "0", "s": "5", "S": "5", "z": "2", "Z": "2", "b": "8", "B": "8"}
)
_PAGE_NUM_ONLY_RE = re.compile(r"^[\d\sIVXLCDMivxlcdmxlı1.]{1,10}$")
_TOC_KEYS = frozenset({"icindekiler", "contents", "tableofcontents", "fihrist"})
_FRONT_OPENING_KEYS = frozenset({"onsoz", "takdim", "giris", "icindekiler", "sunus", "onsuz"})
_STRICT_IMPRINT_KEYS = (
    "isbn",
    "tumhaklarisaklidir",
    "sertifikano",
    "basimevi",
    "matbaacilik",
    "matbaasi",
    "copyright",
)
_TITLE_IMPRINT_KEYS = ("yayinlari", "yayinevi", "dizisi", "kitabevi")
_TOC_LINE_RE = re.compile(
    r"(?:\.{2,}\s*\d{1,4}\s*$|\b(?:[IVXLCDM\d]+\.\s*Bölü\w*|Bölüm|Kitap)\b.*\b\d{1,4}\s*$|\S\s+\d{1,4}\s*$)",
    re.I,
)
_DIVISION_LABEL_RE = re.compile(
    r"^(?:Bölüm|Kısım|Kitap|Chapter|Part|Book|Section)\s+[0-9OoIlıIVXLCDM]{1,6}$",
    re.I,
)
_INLINE_LEFT_COUNTER_RE = re.compile(
    r"^\s*([0-9][0-9OoIlısS\s]{0,5}?)\s+([A-ZÇĞİÖŞÜa-zçğıöşü\"“'‘«—–].*)$"
)
_BLANK_PLACEHOLDER_RE = re.compile(
    r"^(?:this\s+page\s+(?:is\s+)?intentionally\s+left\s+blank|intentionally\s+left\s+blank|bu\s+sayfa\s+boş\s+bırakılmıştır)\.?$",
    re.I,
)
_MACROMAN_OSF_RUN_RE = re.compile(r"[≠∞≤≥∂∑∏π∫ΩΩ]{2,}")
_MACROMAN_OSF_TR = str.maketrans("≠∞≤≥∂∑∏π∫ΩΩ", "01234567899")
_MACROMAN_COPY_RE = re.compile(r"(^|\s)∫(?=\s+[≤∞][≠∞≤≥∂∑∏π∫ΩΩ]{3}\b)")
_MACROMAN_FF_RE = re.compile(r"(?<=[A-Za-z])([√≈∆])(?=[A-Za-z\-\s.,;:!?’”)\]]|$)")
_MACROMAN_FF_MAP = {"√": "ff", "≈": "ffi", "∆": "ffl"}
_MACROMAN_FF_ANY_RE = re.compile(r"[√≈∆]")


def decode_pdf_text(text: str, *, osf_digits: bool = False) -> str:
    """Repair Adobe/MacRoman Expert ff-ligatures, doubled single-quotes, and (when detected) oldstyle digits."""
    if not text:
        return text
    if "√" in text or "≈" in text or "∆" in text:
        pat = _MACROMAN_FF_ANY_RE if osf_digits else _MACROMAN_FF_RE
        text = pat.sub(lambda m: _MACROMAN_FF_MAP[m.group(0)], text)
    if "\u2018\u2018" in text:
        text = text.replace("\u2018\u2018", "\u201c")
    if "\u2019\u2019" in text:
        text = text.replace("\u2019\u2019", "\u201d")
    if osf_digits:
        text = _MACROMAN_COPY_RE.sub(r"\1©", text).translate(_MACROMAN_OSF_TR)
    return text


def _detect_macroman_osf_digits(pdf: pdfium.PdfDocument, n_pages: int) -> bool:
    """Detect PDFs whose Expert/OsF font maps 0–9 to MacRoman math symbols (≠∞≤≥∂∑∏π∫Ω)."""
    sample = sorted({*range(min(10, n_pages)), *(int(i * (n_pages - 1) / 15) for i in range(16))}) if n_pages > 1 else [0]
    hits = 0
    syms: set[str] = set()
    for pi in sample:
        tp = pdf[pi].get_textpage()
        nc = tp.count_chars()
        txt = tp.get_text_range(0, nc) if nc > 0 else ""
        for m in _MACROMAN_OSF_RUN_RE.finditer(txt):
            hits += 1
            syms.update(m.group(0))
            if hits >= 3 and len(syms) >= 3:
                return True
    return False


def fuzzy_layout_key(text: str) -> str:
    s = _ANCHOR_TAG_RE.sub(" ", text)
    s = _INLINE_NOISE_RE.sub(" ", s)
    s = _ITALIC_IL_SLASH_RE.sub("il", s)
    s = _INNER_L_SLASH_RE.sub("l", s)
    s = s.replace("İ", "i").replace("I", "ı").lower().translate(_SLUG_TR)
    key = re.sub(r"[^a-z]", "", s)
    if key.startswith("ll") and len(key) >= 4:
        key = "il" + key[2:]
    elif key.startswith("ill") and len(key) >= 5 and key[3] not in "aeiou":
        key = "il" + key[3:]
    return key


@dataclass(frozen=True)
class FootnoteZone:
    page_index: int  # 0-based
    rule_y: float
    rule_width: float
    is_continuation: bool
    body_first: str
    body_last: str
    fn_text: str


@dataclass(frozen=True)
class ChapterOpening:
    page_index: int  # 0-based
    y_top_ratio: float
    heading_lines: tuple[str, ...]
    fuzzy_key: str


@dataclass(frozen=True)
class MarginCounter:
    page_index: int  # 0-based
    value: int
    y_mid: float
    line_text: str
    side: str  # "left" | "right"


@dataclass(frozen=True)
class BookLayoutProfile:
    page_count: int
    imprint_end_page: int
    toc_pages: tuple[int, ...]
    running_header_keys: frozenset[str]
    part_divider_pages: tuple[int, ...]
    part_divider_keys: frozenset[str]
    chapter_openings: tuple[ChapterOpening, ...]
    footnote_zones: tuple[FootnoteZone, ...]
    verse_margin_counters: tuple[MarginCounter, ...]
    has_macroman_osf_digits: bool = False


def _clean_pdf_lines(raw: str) -> list[str]:
    lns = [ln.strip() for ln in raw.replace("\x02", "-").replace("\u00ad", "-").splitlines() if ln.strip()]
    while lns and _PAGE_NUM_ONLY_RE.fullmatch(lns[-1]):
        lns.pop()
    while lns and _PAGE_NUM_ONLY_RE.fullmatch(lns[0]):
        lns.pop(0)
    return lns


def _parse_counter_token(raw: str, require_digit: bool = True) -> int | None:
    s = raw.strip().lstrip("-–—").strip()
    if not s or len(s) > 8:
        return None
    if require_digit and not any(c.isdigit() for c in s):
        return None
    cleaned = re.sub(r"\s+", "", s).translate(_OCR_COUNTER_TR)
    if not cleaned.isdigit():
        return None
    val = int(cleaned)
    return val if 1 <= val <= 5000 else None


def _is_meaningful_title_line(text: str) -> bool:
    s = text.strip()
    if not s or _PAGE_NUM_ONLY_RE.fullmatch(s):
        return False
    letters = [c for c in s if c.isalpha()]
    non_space = [c for c in s if not c.isspace()]
    if len(letters) < 3 or len(letters) / max(1, len(non_space)) < 0.60:
        return False
    return True


_FN_NUM_START_RE = re.compile(r"^(?:\d{1,3}[.)]?\s+\S|[*†‡§](?:\s+\S|[A-ZÇĞİÖŞÜ]))")


def _spurious_gen_spaces(tp: pdfium.PdfTextPage, full_text: str, a: int, b: int) -> set[int]:
    """Return indices of PDFium-synthesized spaces inserted inside tracked/italic words."""
    drop: set[int] = set()
    hs = [
        cb[3] - cb[1]
        for ci in range(a, b)
        if full_text[ci].isalnum()
        for cb in (tp.get_charbox(ci, loose=False),)
        if cb[3] - cb[1] > 1.0
    ]
    line_h = sorted(hs)[int(len(hs) * 0.85)] if hs else 8.0
    cands: list[tuple[int, str, str, float, float]] = []
    for ci in range(a, b):
        if full_text[ci] != " " or pdfium_c.FPDFText_IsGenerated(tp, ci) != 1:
            continue
        p = ci - 1
        while p >= a and full_text[p] == " ":
            p -= 1
        n = ci + 1
        while n < b and full_text[n] == " ":
            n += 1
        if p < a or n >= b:
            continue
        cp, cn = full_text[p], full_text[n]
        bp, bn = tp.get_charbox(p, loose=False), tp.get_charbox(n, loose=False)
        gap = bn[0] - bp[2]
        ref_h = max(line_h, bp[3] - bp[1], bn[3] - bn[1], 1.0)
        cands.append((ci, cp, cn, gap, gap / ref_h))

    letter_gaps = [
        gap for _, cp, cn, gap, r in cands
        if (cp.isalpha() or cp in "'’") and (cn.isalpha() or cn in "'’") and r < 0.72
    ]
    track_gap = median(letter_gaps) if len(letter_gaps) >= 5 else 0.0

    for ci, cp, cn, gap, ratio in cands:
        if cp.isdigit() and cn.isdigit() and ratio < 0.78:
            drop.add(ci)
        elif (cp.isalpha() or cp in "'’") and (cn.isalpha() or cn in "'’"):
            thresh = 0.50 if (cp.islower() and cn.isupper() and cn != "İ") else 0.58
            if ratio < thresh or (
                track_gap > 0.0 and not (cp.islower() and cn.isupper() and cn != "İ")
                and gap < track_gap * 1.48 and ratio < 0.70
            ):
                drop.add(ci)
    return drop


def _detect_ruleless_footnote_y(
    vsegs: list[tuple[float, float, float, float, str, int, int]], h: float, f_cut: float
) -> float:
    """Detect bottom footnote block separated by font-size drop + vertical gap when no horizontal rule exists."""
    content = [
        s for s in vsegs
        if s[1] > f_cut
        and not (_PAGE_NUM_ONLY_RE.fullmatch(s[4]) and (0.5 * (s[1] + s[3]) < h * 0.08 or 0.5 * (s[1] + s[3]) > h * 0.93))
    ]
    if len(content) < 4:
        return 0.0
    body_hs = sorted(
        s[3] - s[1]
        for s in content
        if len(s[4]) >= 18 and 5.5 <= (s[3] - s[1]) <= 14.0
    )
    if len(body_hs) < 3:
        return 0.0
    body_h = body_hs[int(len(body_hs) * 0.70)]
    if body_h < 6.0:
        return 0.0
    body_gaps = [
        content[i][1] - content[i + 1][3]
        for i in range(len(content) - 1)
        if abs((content[i][3] - content[i][1]) - body_h) <= 1.2
        and abs((content[i + 1][3] - content[i + 1][1]) - body_h) <= 1.2
        and 0.5 < (content[i][1] - content[i + 1][3]) < body_h * 1.5
    ]
    med_gap = median(body_gaps) if body_gaps else body_h * 0.35

    # Walk upward from bottom collecting contiguous smaller-font footnote lines (<= 0.88 * body_h)
    fn_start = len(content)
    for i in range(len(content) - 1, 0, -1):
        s = content[i]
        if s[3] > h * 0.52 or (s[3] - s[1]) > body_h * 0.88:
            break
        fn_start = i
    if fn_start >= len(content) or fn_start == 0:
        return 0.0
    fn_slice = content[fn_start:]
    # Require at least one numbered/symbol footnote marker and a clear gap from the body line above
    if not any(_FN_NUM_START_RE.match(s[4].strip()) for s in fn_slice):
        return 0.0
    above = content[fn_start - 1]
    gap = above[1] - fn_slice[0][3]
    if gap < max(body_h * 0.85, med_gap * 2.0):
        return 0.0
    return 0.5 * (above[1] + fn_slice[0][3])


def _extract_visual_segments(
    tp: pdfium.PdfTextPage, full_text: str, *, osf_digits: bool = False
) -> list[tuple[float, float, float, float, str, int, int]]:
    """Return non-empty visual segments `(x0, y0, x1, y1, text, start_ci, end_ci)` sorted top-to-bottom."""
    segs: list[tuple[float, float, float, float, str, int, int]] = []
    n_chars = len(full_text)
    pos = 0
    while pos < n_chars:
        nl = full_text.find("\n", pos)
        line_end = n_chars if nl < 0 else nl
        raw_end = line_end - 1 if line_end > pos and full_text[line_end - 1] == "\r" else line_end
        if raw_end > pos:
            chunk = full_text[pos:raw_end]
            sub_spans: list[tuple[int, int]] = []
            if "\ufffe" in chunk or "\x02" in chunk or "\u00ad" in chunk:
                s0 = pos
                for ci in range(pos, raw_end):
                    if full_text[ci] in ("\ufffe", "\x02", "\u00ad"):
                        if ci > s0:
                            sub_spans.append((s0, ci))
                        s0 = ci + 1
                if raw_end > s0:
                    sub_spans.append((s0, raw_end))
            else:
                sub_spans.append((pos, raw_end))

            merged_subs: list[tuple[float, float, float, float, int, int]] = []
            for a, b in sub_spans:
                i0 = a
                while i0 < b and full_text[i0].isspace():
                    i0 += 1
                i1 = b - 1
                while i1 >= i0 and full_text[i1].isspace():
                    i1 -= 1
                if i0 > i1:
                    continue
                bx0 = tp.get_charbox(i0, loose=True)
                bx1 = tp.get_charbox(i1, loose=True) if i1 > i0 else bx0
                if i1 > i0 and abs(0.5 * (bx0[1] + bx0[3]) - 0.5 * (bx1[1] + bx1[3])) > 6.0:
                    cur_s = i0
                    cur_bx = bx0
                    for ck in range(i0 + 1, i1 + 1):
                        if full_text[ck].isspace():
                            continue
                        cb = tp.get_charbox(ck, loose=True)
                        if abs(0.5 * (cb[1] + cb[3]) - 0.5 * (cur_bx[1] + cur_bx[3])) > 6.0:
                            merged_subs.append((cur_bx[0], cur_bx[1], cur_bx[2], cur_bx[3], cur_s, ck))
                            cur_s = ck
                            cur_bx = cb
                        else:
                            cur_bx = (min(cur_bx[0], cb[0]), min(cur_bx[1], cb[1]), max(cur_bx[2], cb[2]), max(cur_bx[3], cb[3]))
                    merged_subs.append((cur_bx[0], cur_bx[1], cur_bx[2], cur_bx[3], cur_s, b))
                    continue
                x0 = min(bx0[0], bx1[0])
                y0 = min(bx0[1], bx1[1])
                x1 = max(bx0[2], bx1[2])
                y1 = max(bx0[3], bx1[3])
                ym = 0.5 * (y0 + y1)
                if merged_subs and abs(ym - 0.5 * (merged_subs[-1][1] + merged_subs[-1][3])) <= 6.0:
                    px0, py0, px1, py1, pa, _ = merged_subs[-1]
                    merged_subs[-1] = (min(px0, x0), min(py0, y0), max(px1, x1), max(py1, y1), pa, b)
                else:
                    merged_subs.append((x0, y0, x1, y1, a, b))

            for x0, y0, x1, y1, a, b in merged_subs:
                drop_sp = _spurious_gen_spaces(tp, full_text, a, b)
                raw_s = "".join(full_text[ci] for ci in range(a, b) if ci not in drop_sp) if drop_sp else full_text[a:b]
                txt = raw_s.replace("\ufffe", "-").replace("\x02", "-").replace("\u00ad", "-").strip()
                if txt and b < raw_end and full_text[b] in ("\ufffe", "\x02", "\u00ad") and not txt.endswith("-"):
                    txt += "-"
                if txt:
                    txt = decode_pdf_text(txt, osf_digits=osf_digits)
                    segs.append((x0, y0, x1, y1, txt, a, b))
        pos = line_end + 1
    segs.sort(key=lambda s: (-0.5 * (s[1] + s[3]), s[0]))
    return segs


_LAYOUT_PROFILE_CACHE: dict[tuple[str, int, int], BookLayoutProfile] = {}


def extract_book_layout(pdf_path: Path | str | None) -> BookLayoutProfile | None:
    if not pdf_path:
        return None
    p = Path(pdf_path)
    if not p.is_file():
        return None
    resolved = str(p.resolve())
    st = p.stat()
    cache_key = (resolved, st.st_mtime_ns, st.st_size)
    if cache_key in _LAYOUT_PROFILE_CACHE:
        return _LAYOUT_PROFILE_CACHE[cache_key]

    pdf = pdfium.PdfDocument(resolved)
    try:
        n_pages = len(pdf)
        has_macroman_osf = _detect_macroman_osf_digits(pdf, n_pages)
        raw_fn_pages: list[tuple[int, float, float, float, str, str, str]] = []
        page_dims: list[tuple[float, float]] = []
        page_big_img_ratio: list[float] = []
        page_body_segs: list[list[tuple[float, float, float, float, str]]] = []
        verse_counters: list[MarginCounter] = []

        for pi in range(n_pages):
            page = None
            tp = None
            obj = None
            try:
                page = pdf[pi]
                w, h = page.get_size()
                page_dims.append((w, h))
                n_obj = pdfium_c.FPDFPage_CountObjects(page)
                raw_rules: list[tuple[float, float, float, float]] = []
                img_strips: list[tuple[float, float, float, float, float]] = []
                big_img_area = 0.0
                for oi in range(n_obj):
                    obj = pdfium_c.FPDFPage_GetObject(page, oi)
                    t = pdfium_c.FPDFPageObj_GetType(obj)
                    if t in (2, 3):
                        left, bottom, right, top = (
                            ctypes.c_float(),
                            ctypes.c_float(),
                            ctypes.c_float(),
                            ctypes.c_float(),
                        )
                        if pdfium_c.FPDFPageObj_GetBounds(
                            obj, ctypes.byref(left), ctypes.byref(bottom), ctypes.byref(right), ctypes.byref(top)
                        ):
                            bw, bh = right.value - left.value, top.value - bottom.value
                            if bw > 35 and bh < 6 and h * 0.06 < bottom.value < h * 0.72:
                                raw_rules.append((left.value, bottom.value, right.value, top.value))
                            elif t == 3 and bw > w * 0.75 and 6 <= bh < 45 and h * 0.025 < bottom.value < h * 0.28:
                                img_strips.append((left.value, bottom.value, right.value, top.value, bw))
                            if t == 3 and bw > 0 and bh > 0 and (bw * bh) > 0.15 * w * h:
                                big_img_area += bw * bh
                    obj = None

                page_big_img_ratio.append(big_img_area / max(1.0, w * h))
                raw_rules.sort(key=lambda x: x[3])
                merged: list[tuple[float, float, float, float, float]] = []
                for l_v, b_v, r_v, t_v in raw_rules:
                    if merged and abs(t_v - merged[-1][3]) < 4.0:
                        pl, pb, pr, pt, _ = merged[-1]
                        nl, nr = min(pl, l_v), max(pr, r_v)
                        merged[-1] = (nl, min(pb, b_v), nr, max(pt, t_v), nr - nl)
                    else:
                        merged.append((l_v, b_v, r_v, t_v, r_v - l_v))

                rule = None
                if len(merged) == 1:
                    rule = merged[0]
                elif len(merged) == 2 and merged[0][3] < h * 0.50 and merged[1][3] > h * 0.60:
                    rule = merged[0]
                elif not merged and len(img_strips) == 1:
                    rule = img_strips[0]

                tp = page.get_textpage()
                f_cut = h * 0.045
                n_chars = tp.count_chars()
                full_text = tp.get_text_range(0, n_chars) if n_chars > 0 else ""
                vsegs = _extract_visual_segments(tp, full_text, osf_digits=has_macroman_osf)
                if rule is not None:
                    ry, rw = rule[3], rule[4]
                else:
                    ry = _detect_ruleless_footnote_y(vsegs, h, f_cut)
                    rw = 0.0
                if ry > 0.0:
                    body_lns = _clean_pdf_lines(tp.get_text_bounded(0, ry, w, h * 0.96))
                    fn_lns = _clean_pdf_lines(tp.get_text_bounded(0, f_cut, w, ry))
                else:
                    body_lns = _clean_pdf_lines(tp.get_text_bounded(0, f_cut, w, h * 0.96))
                    fn_lns = []
                raw_fn_pages.append(
                    (
                        pi,
                        ry,
                        rw,
                        w,
                        body_lns[0] if body_lns else "",
                        body_lns[-1] if body_lns else "",
                        " ".join(fn_lns),
                    )
                )

                fn_ceil = ry if ry > 0.0 else f_cut
                kept_segs: list[tuple[float, float, float, float, str]] = []
                right_nums: list[tuple[int, float]] = []
                left_nums: list[tuple[int, float]] = []
                alpha_x0s = [
                    s[0]
                    for s in vsegs
                    if s[1] >= fn_ceil and sum(c.isalpha() for c in s[4]) >= 6 and s[0] < w * 0.60
                ]
                body_x0 = median(alpha_x0s) if len(alpha_x0s) >= 4 else w * 0.14

                for x0, y0, x1, y1, txt, a_ci, b_ci in vsegs:
                    ym = 0.5 * (y0 + y1)
                    if y1 <= f_cut or (ry > 0.0 and ym < ry):
                        continue
                    if _PAGE_NUM_ONLY_RE.fullmatch(txt) and (ym < h * 0.08 or ym > h * 0.93 or x0 >= w * 0.70 or x1 <= body_x0 - 4.0):
                        if h * 0.08 <= ym <= h * 0.91:
                            cval = _parse_counter_token(txt, require_digit=True)
                            if cval is not None and cval % 5 == 0:
                                if x0 >= w * 0.70:
                                    right_nums.append((cval, ym))
                                elif x1 <= body_x0 - 4.0:
                                    left_nums.append((cval, ym))
                        continue

                    m_inl = _INLINE_LEFT_COUNTER_RE.match(txt)
                    if m_inl and h * 0.08 <= ym <= h * 0.91 and x0 <= body_x0 - 5.0:
                        cval = _parse_counter_token(m_inl.group(1), require_digit=True)
                        if cval is not None and cval % 5 == 0:
                            # Confirm gap between margin counter and verse column on textpage
                            rel_alpha = full_text.find(m_inl.group(2)[:3], a_ci, b_ci)
                            if rel_alpha > a_ci:
                                ax0 = tp.get_charbox(rel_alpha, loose=True)[0]
                                if ax0 - x0 >= 8.0:
                                    clean_verse = m_inl.group(2).strip()
                                    verse_counters.append(MarginCounter(pi, cval, ym, clean_verse, "left"))
                                    kept_segs.append((ax0, y0, x1, y1, clean_verse))
                                    continue

                    kept_segs.append((x0, y0, x1, y1, txt))

                if right_nums or left_nums:
                    cand_lines = [
                        (0.5 * (s[1] + s[3]), s[4])
                        for s in kept_segs
                        if sum(c.isalpha() for c in s[4]) >= 4 and s[3] / max(1.0, h) < 0.89
                    ]
                    for side_lbl, num_list in (("right", right_nums), ("left", left_nums)):
                        for cval, nym in num_list:
                            best = min(cand_lines, key=lambda cl: abs(cl[0] - nym), default=None)
                            if best is not None and abs(best[0] - nym) <= 6.0:
                                verse_counters.append(MarginCounter(pi, cval, nym, best[1], side_lbl))

                page_body_segs.append(kept_segs)
            finally:
                obj = None
                tp = None
                page = None

        has_narrow = any(0 < rw <= w * 0.55 for _, _, rw, w, _, _, fn_t in raw_fn_pages if fn_t)
        footnote_zones = tuple(
            FootnoteZone(pi, ry, rw, has_narrow and rw > w * 0.55, b_first, b_last, fn_t)
            for pi, ry, rw, w, b_first, b_last, fn_t in raw_fn_pages
        )

        # 1. TOC pages
        toc_set: set[int] = set()
        for pi, segs in enumerate(page_body_segs):
            if not (pi < 25 or pi >= max(0, n_pages - 15)):
                continue
            top_keys = {fuzzy_layout_key(s[4]) for s in segs[:3]}
            if top_keys & _TOC_KEYS:
                toc_set.add(pi)
            elif (pi - 1) in toc_set:
                toc_hits = sum(1 for s in segs if _TOC_LINE_RE.search(s[4]))
                if toc_hits >= 3:
                    toc_set.add(pi)
        toc_pages = tuple(sorted(toc_set))

        # 2. Imprint end page (0-based inclusive; -1 if none)
        imprint_end = 0 if n_pages > 0 else -1
        first_toc = toc_pages[0] if toc_pages and toc_pages[0] < 15 else 12
        for pi in range(min(n_pages, first_toc)):
            segs = page_body_segs[pi]
            if not segs:
                if pi <= 2:
                    imprint_end = max(imprint_end, pi)
                continue
            l0_key = fuzzy_layout_key(segs[0][4])
            if l0_key in _FRONT_OPENING_KEYS:
                break
            joined_key = fuzzy_layout_key(" ".join(s[4] for s in segs))
            if any(k in joined_key for k in _STRICT_IMPRINT_KEYS):
                imprint_end = max(imprint_end, pi)
            elif pi <= 3 and any(k in joined_key for k in _TITLE_IMPRINT_KEYS):
                imprint_end = max(imprint_end, pi)

        # 3. Running header & footer keys (top y1/h >= 0.89 or bottom margin y0/h <= 0.09 repeating >= 3 pages)
        top_key_counts: Counter[str] = Counter()
        bot_key_counts: Counter[str] = Counter()
        bot_key_ys: dict[str, list[float]] = {}
        page_top_key: list[str] = [""] * n_pages
        for pi, segs in enumerate(page_body_segs):
            if not segs:
                continue
            _, h = page_dims[pi]
            _, y0_t, _, y1_t, txt_t = segs[0]
            gap_l1 = (y0_t - segs[1][3]) / max(1.0, h) if len(segs) >= 2 else 0.0
            if (
                y1_t / max(1.0, h) >= 0.89
                and len(txt_t) <= 85
                and gap_l1 < 0.055
                and not _DIVISION_LABEL_RE.match(txt_t.strip())
            ):
                fk = fuzzy_layout_key(txt_t)
                if len(fk) >= 4:
                    page_top_key[pi] = fk
                    if pi > imprint_end and pi not in toc_set:
                        top_key_counts[fk] += 1
            if len(segs) >= 2 and pi > imprint_end and pi not in toc_set:
                _, y0_b, _, _, txt_b = segs[-1]
                s_b = txt_b.strip()
                if (
                    y0_b / max(1.0, h) <= 0.09
                    and len(txt_b) <= 85
                    and not _DIVISION_LABEL_RE.match(s_b)
                    and not _FN_NUM_START_RE.match(s_b)
                ):
                    fk_b = fuzzy_layout_key(txt_b)
                    if len(fk_b) >= 4:
                        bot_key_counts[fk_b] += 1
                        bot_key_ys.setdefault(fk_b, []).append(y0_b)

        def _cluster_running(counts: Counter[str], y_map: dict[str, list[float]] | None = None) -> set[str]:
            clusters: list[list[str]] = []
            for fk, _ in counts.most_common():
                placed = False
                for cl in clusters:
                    if fk == cl[0] or SequenceMatcher(None, fk, cl[0]).ratio() >= 0.76:
                        cl.append(fk)
                        placed = True
                        break
                if not placed:
                    clusters.append([fk])
            out: set[str] = set()
            for cl in clusters:
                if sum(counts[x] for x in cl) < 3:
                    continue
                if y_map is not None:
                    ys = [y for x in cl for y in y_map.get(x, ())]
                    if ys and (max(ys) - min(ys)) > 12.0:
                        continue
                out.update(cl)
            return out

        running_header_keys = frozenset(
            _cluster_running(top_key_counts) | _cluster_running(bot_key_counts, bot_key_ys)
        )

        # 4. Part dividers (standalone half-title pages, excluding figure/map pages)
        part_pages: list[int] = []
        part_keys: set[str] = set()
        for pi in range(max(0, imprint_end + 1), n_pages):
            if pi in toc_set or page_big_img_ratio[pi] > 0.35:
                continue
            meaningful = [s for s in page_body_segs[pi] if _is_meaningful_title_line(s[4])]
            if not (1 <= len(meaningful) <= 2):
                continue
            combined = " ".join(s[4].strip() for s in meaningful)
            if _BLANK_PLACEHOLDER_RE.match(combined):
                continue
            letters = [c for c in combined if c.isalpha()]
            if not (3 <= len(letters) <= 45):
                continue
            if re.search(r"[.!?…:;]\s*$", combined) and not re.match(r"^[IVXLCDM\d]+\.\s*\w+$", combined):
                continue
            _, h = page_dims[pi]
            top_ratio = meaningful[0][3] / max(1.0, h)
            if not (0.25 <= top_ratio <= 0.985):
                continue
            fk = fuzzy_layout_key(combined)
            if top_ratio >= 0.89 and fk in running_header_keys and (meaningful[0][3] - meaningful[0][1]) < 12.0:
                continue
            if len(fk) >= 3:
                part_pages.append(pi)
                part_keys.add(fk)

        # 5. True chapter openings (sinkage <= 0.88 or display drop >= 0.055*H on non-running-header pages)
        part_page_set = set(part_pages)
        openings: list[ChapterOpening] = []
        for pi in range(max(0, imprint_end + 1), n_pages):
            if pi in toc_set or pi in part_page_set or page_big_img_ratio[pi] > 0.35:
                continue
            segs = page_body_segs[pi]
            if len(segs) < 2:
                continue
            l0 = segs[0]
            _, h = page_dims[pi]
            top_ratio = l0[3] / max(1.0, h)
            if top_ratio >= 0.89 and page_top_key[pi] in running_header_keys:
                continue
            if not _is_meaningful_title_line(l0[4]) or len(l0[4]) > 95:
                continue
            if re.search(r"[.!;:]\s*$", l0[4]) and not re.match(r"^[IVXLCDM\d]+\.", l0[4]):
                continue
            gap_l1 = (l0[1] - segs[1][3]) / max(1.0, h)
            has_sinkage = 0.42 <= top_ratio <= 0.885
            has_display_drop = top_ratio > 0.885 and gap_l1 >= 0.055
            if not (has_sinkage or has_display_drop):
                continue
            hlines = [l0[4]]
            is_div_label = bool(_DIVISION_LABEL_RE.match(l0[4].strip()))
            max_gap_prev = 0.16 if is_div_label else 0.045
            for nxt in segs[1:4]:
                gap_prev = (segs[len(hlines) - 1][1] - nxt[3]) / max(1.0, h)
                if len(nxt[4]) <= 80 and gap_prev <= max_gap_prev and not re.search(r"[.!?:;]\s*$", nxt[4]):
                    if len(segs) > len(hlines) + 1:
                        gap_after = (nxt[1] - segs[len(hlines) + 1][3]) / max(1.0, h)
                        if gap_after >= 0.025:
                            hlines.append(nxt[4])
                            max_gap_prev = 0.045
                            continue
                break
            fk = fuzzy_layout_key(hlines[0])
            if len(fk) >= 3:
                openings.append(ChapterOpening(pi, round(top_ratio, 4), tuple(hlines), fk))

        profile = BookLayoutProfile(
            page_count=n_pages,
            imprint_end_page=imprint_end,
            toc_pages=toc_pages,
            running_header_keys=running_header_keys,
            part_divider_pages=tuple(part_pages),
            part_divider_keys=frozenset(part_keys),
            chapter_openings=tuple(openings),
            footnote_zones=footnote_zones,
            verse_margin_counters=tuple(verse_counters),
            has_macroman_osf_digits=has_macroman_osf,
        )
        _LAYOUT_PROFILE_CACHE[cache_key] = profile
        return profile
    finally:
        gc.collect()
        pdf.close()
# @end PDF-MD-LAYOUT
