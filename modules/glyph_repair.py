"""Repair ClearScan PDF text-layer corruption via structural scan, adaptive ClearScan probe, and bidirectional OCR reconciliation."""
from __future__ import annotations

import ctypes
import gc
import hashlib
import json
import math
import os
import re
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median
from typing import NamedTuple

import numpy as np
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_raw
import yaml
from PIL import Image

from modules.pdf_layout import _extract_visual_segments, extract_book_layout

# @start PDF-MD-GLYPH
_CACHE = Path("/tmp/glyph_repair_ocr.json")
_MODEL_REPO = "PaddlePaddle/latin_PP-OCRv5_mobile_rec_onnx"
_MODEL_COMMIT = "89d3a50e2c27e2e7cceeab0e944c25c807d5db4f"
_ONNX_STATE = None
_PROBE_MEMO: dict[tuple[str, int, int], bool] = {}

_EDGE = ".,!?'\"“”‘’«»()[]·"
_LEAD_PUNCT_RE = re.compile(r"^([\"“'‘«(\[]*)")
_TRAIL_PUNCT_RE = re.compile(r"([.,!?;:\"”'’»)\]]*)$")
_FENCE_MASK_RE = re.compile(r"(?m)^(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^\1[ \t]*$|\Z)")
_MD_CALLOUT_TAIL_RE = re.compile(r"((?:\[\^[^\]]+\]|<sup>\s*[^<]+\s*</sup>)+)$", re.I)
_STEM_CIRC_I_RE = re.compile(r"Î(?=[BCDFGHIJKLMNPRSŞTVYZÇĞ])")

_BAD = re.compile(
    r"[\ufffd\ue000-\uf8ff]"
    r"|[A-Za-zÇĞİÖŞÜçğıöşü][:;?<>_\\*/]|(?:[:;?<>_\\*]|//|1/)[A-Za-zÇĞİÖŞÜçğıöşü]"
    r"|\d[:;?<>]\d"
    r"|[A-Za-zÇĞİÖŞÜçğıöşü]\d[A-Za-zÇĞİÖŞÜçğıöşü]|\d[A-Za-zÇĞİÖŞÜçğıöşü]{2,}"
    r"|[a-zçğıöşü][.,][a-zçğıöşü]"
    r"|[a-zçğıöşü][A-ZÇĞİÖŞÜ]"
    r"|[A-ZÇĞİÖŞÜ]{2,}[a-zçğıöşü][A-ZÇĞİÖŞÜ]*"
)
_FAKE_BOX = frozenset({
    "ın", "in", "rn", "nı", "lc", "ic", "ıı", "ii", "iı", "İı",
    "filı", "Alı", "riı", "ğal", "al", "lm", "lial",
})
_RARE_MAX_LINES = 125
_WORD = re.compile(r"[A-Za-zÇĞİÖŞÜçğıöşüİıÂâÊêÎîÔôÛû'’\-]+")
_ABBR = re.compile(r"[A-Za-zÇĞİÖŞÜçğıöşüİı]+\.'[A-Za-zÇĞİÖŞÜçğıöşüİı]+")
_SUP = re.compile(r"<sup>\s*(\d+)\s*</sup>", re.I)
_LETTERS = re.compile(r"[^A-Za-zÇĞİÖŞÜçğıöşüİı]+")
_TR_LATIN_CHAR = re.compile(r"[A-Za-zÇĞİÖŞÜçğıöşüİıÂâÊêÎîÔôÛû]")
_GREEK_CHAR = re.compile(r"[\u0370-\u03ff\u1f00-\u1fff]")

_VOWELS = frozenset("aeıioöuüAEIİOÖUÜâîûÂÎÛ")
_VALID_CODAS = frozenset({
    "rk", "rt", "rp", "rs", "rş", "rç", "rf", "rh", "rm", "rn",
    "lk", "lt", "lp", "ls", "lç", "lf", "lm",
    "nk", "nt", "ns", "nç", "nz",
    "st", "sk", "sp", "şt", "şk", "ft", "ht", "kt", "ks", "ps",
})
_VALID_ONSETS = frozenset({
    "kr", "pr", "tr", "fr", "gr", "br", "dr",
    "kl", "pl", "bl", "fl", "gl",
    "st", "sp", "sk", "sf", "sm", "sn",
    "kh", "ph", "th", "ps", "ks", "mn",
})
_COMMON_SHORT_WORDS = frozenset({
    "ve", "de", "da", "ki", "mi", "mı", "mu", "mü", "bir", "bu", "şu",
    "ne", "o", "ile", "için", "gibi", "daha", "çok", "az", "en", "hem",
    "ya", "ama", "her", "iki", "üç", "on", "bin", "yüz", "kez", "tek",
})


def _has_foreign_letters(text: str) -> bool:
    for tok in text.split():
        letters = [c for c in tok if c.isalpha()]
        if not letters or all(_GREEK_CHAR.match(c) for c in letters):
            continue
        if any(not _TR_LATIN_CHAR.match(c) for c in letters):
            return True
    return False


def _ascii_fold(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text.replace("ı", "i").replace("İ", "i").casefold())
    return "".join(c for c in nfkd if not unicodedata.combining(c) and c.isalnum())


def _is_subseq(sub: str, full: str) -> bool:
    it = iter(full)
    return all(ch in it for ch in sub)


def _phon_suspect(word: str) -> bool:
    if "\ufffd" in word or "/" in word or _bad(word):
        return True
    letters = "".join(c for c in word if c.isalpha())
    if len(letters) < 2:
        return len(letters) == 1 and letters.lower() not in ("o", "a", "e")
    if re.fullmatch(r"[IVXLCDM]+", letters):
        return False
    low = letters.replace("İ", "i").replace("I", "ı").lower()
    if not any(c in _VOWELS for c in low):
        return True
    if len(low) >= 3 and low[-1] not in _VOWELS and low[-2] not in _VOWELS and low[-2:] not in _VALID_CODAS:
        return True
    if len(low) >= 3 and low[0] not in _VOWELS and low[1] not in _VOWELS and low[:2] not in _VALID_ONSETS:
        return True
    if re.search(r"[bcçdfgğhjklmnprsştvyz]{4}", low):
        return True
    if re.search(r"[aeıioöuü]{2}", low):
        return True
    if re.search(r"(?:my|ly|ty|ny|sy|zy|rr|nn|mm|şş|çç|ğğ|[bcçdfgğhjklmnprsştvyz]ll)", low):
        return True
    if len(low) >= 6 and low.endswith(("lan", "len")):
        return True
    return False


class RepairReport:
    def __init__(self, lines, replaced, unresolved):
        self.lines = lines
        self.replaced = replaced
        self.unresolved = unresolved


class LineJob(NamedTuple):
    raw: str
    norm: str
    page_idx: int
    crop_box: tuple[float, float, float, float]
    n_boxes: int
    rare_font: bool
    bad_words: frozenset[str]


def _core(word):
    c = re.sub(r"[:;?]+$", "", word.strip(_EDGE))
    c = re.sub(r"\?\d+$", "", c)
    return re.sub(r"(?<=[A-Za-zÇĞİÖŞÜçğıöşü.?])\d+$", "", c)


def _norm_pdf(text):
    return text.replace("\ufffe", "-").replace("\u00ad", "-").replace("\x02", "")


def _norm_ocr(text):
    text = re.sub(r"</?(?:br|i|b|u|em|strong|sup|sub|del|s|mark|span|math)\s*/?>", "", text, flags=re.I)
    return _STEM_CIRC_I_RE.sub("İ", text)


def _bad(word):
    return bool(_BAD.search(_core(word)))


def _repairable(word, bad_words):
    c = _core(word)
    return c in bad_words or _bad(c) or "\ufffd" in word


def _skel(text):
    return _LETTERS.sub("", text).casefold()


def _alike(a, b):
    if "\ufffd" in a or "\ufffd" in b or re.search(r"\d", a + b):
        return SequenceMatcher(None, _core(a), _core(b)).ratio()
    sa, sb = _skel(a), _skel(b)
    if not sa or not sb:
        return 0.0
    return SequenceMatcher(None, sa, sb).ratio()


def _ok(src, dst):
    dst = dst.strip()
    if not dst or not (len(src) - 4 <= len(dst) <= len(src) + 4):
        return False
    if _BAD.search(dst) or _has_foreign_letters(dst):
        return False
    return bool(_WORD.fullmatch(dst.strip(_EDGE)) or _ABBR.fullmatch(dst))


def _accept(src, dst):
    src_c = _core(src)
    sup = _SUP.search(dst)
    if sup:
        body = _tidy(src, _SUP.sub("", dst).strip(" :."))
        if body and re.fullmatch(re.escape(body) + r":\d+", src_c):
            return f"{body}<sup>{sup.group(1)}</sup>"
        return None
    tidy = _tidy(src, dst)
    if _ok(src_c, tidy) or (_ABBR.fullmatch(tidy) and len(src_c) - 4 <= len(tidy) <= len(src_c) + 3):
        return tidy
    if "\ufffd" in src and re.fullmatch(r"\d+\ufffd", src_c):
        m = re.search(r"\d{4}", dst)
        if m and len(m.group()) == 4:
            return _tidy(src, m.group())
    return None


def _tr_cap_first(src: str, dst: str) -> str:
    if not dst:
        return dst
    if src[:1] == "İ" and dst[:1] in ("i", "I"):
        return "İ" + dst[1:]
    if src[:1].isupper() and dst[:1].islower() and not dst.isupper():
        up = "İ" if dst[:1] == "i" and src[:1] == "İ" else dst[:1].upper()
        return up + dst[1:]
    return dst


def _tidy(src, dst):
    src, dst = _core(src), dst.replace("’", "'").replace("´", "'").strip()
    while dst and dst[-1] in _EDGE:
        dst = dst[:-1]
    while dst and dst[0] in _EDGE:
        dst = dst[1:]
    return _tr_cap_first(src, dst)


def _split_punct_sup(tok: str, sup_tokens: set[str] | frozenset[str]) -> tuple[str, str, str]:
    m_lead = _LEAD_PUNCT_RE.match(tok)
    lead = m_lead.group(1) if m_lead else ""
    rest = tok[len(lead):]
    if sup_tokens:
        m_sup = re.search(r"([.,!?;:\"”'’)\]]*)(\d{1,3}|[*†‡§])([.,!?;:\"”'’)\]]*)$", rest)
        if m_sup and m_sup.group(2) in sup_tokens and any(c.isalpha() for c in rest[:m_sup.start(2)]):
            core = rest[:m_sup.start(1)]
            trail = rest[m_sup.start(1):]
            return lead, core, trail
    m_trail = _TRAIL_PUNCT_RE.search(rest)
    trail = m_trail.group(1) if m_trail else ""
    core = rest[: len(rest) - len(trail)] if trail else rest
    return lead, core, trail


def _merge_same_fold_chars(p_core: str, o_core: str) -> str:
    if len(p_core) != len(o_core):
        return p_core if not _bad(p_core) else o_core
    all_up = p_core.isupper() or o_core.isupper()
    out: list[str] = []
    for pc, oc in zip(p_core, o_core):
        if pc == oc:
            out.append(pc)
        elif oc in "âîûÂÎÛ" and pc in "aiuAIU":
            out.append(oc)
        elif all_up and pc in ("I", "i") and oc == "İ":
            out.append("İ")
        elif pc in "şğüöçŞĞÜÖÇıİ" and oc in "sguocSGUOCiI":
            out.append(pc)
        elif _bad(p_core):
            out.append(oc)
        else:
            out.append(pc)
    return "".join(out)


def _reconcile_word_pair(p_tok: str, o_tok: str, sup_set: set[str] | frozenset[str]) -> str:
    p_lead, p_core, p_trail = _split_punct_sup(p_tok, sup_set)
    _, o_core, o_trail = _split_punct_sup(o_tok.replace("’", "'"), frozenset())
    p_core_norm = p_core.replace("’", "'")
    if not o_core or _has_foreign_letters(o_core) or _bad(o_core):
        return p_tok
    pf = _ascii_fold(p_core_norm)
    of = _ascii_fold(o_core)
    if not pf or not of:
        return p_tok

    # Preserve Roman numeral dot if OCR restored numeral (e.g. X. -> XIX.)
    if re.fullmatch(r"[IVXLCDM]+", o_core) and (p_trail.startswith(".") or o_trail.startswith(".")):
        dot = p_trail if p_trail else "."
        if re.fullmatch(r"[IVXLCDMlIı1x]+", p_core_norm):
            return f"{p_lead}{o_core}{dot}"

    if pf == of:
        merged = _merge_same_fold_chars(p_core_norm, o_core)
        return f"{p_lead}{merged}{p_trail}"

    if len(of) < len(pf):
        if "rn" in p_core_norm and p_core_norm.replace("rn", "m") == o_core:
            return f"{p_lead}{o_core}{p_trail}"
        if (_bad(p_core_norm) or "\ufffd" in p_core_norm or "ıı" in p_core_norm) and SequenceMatcher(None, pf, of).ratio() >= 0.72:
            return f"{p_lead}{o_core}{p_trail}"
        return p_tok

    if len(of) > len(pf):
        if len(of) - len(pf) > 6:
            return p_tok
        if "'" in p_core_norm and "'" not in o_core and not _bad(p_core_norm):
            return p_tok
        ratio = SequenceMatcher(None, pf, of).ratio()
        if _is_subseq(pf, of) or ratio >= 0.62 or ("\ufffd" in p_core_norm and ratio >= 0.45):
            fixed = _tr_cap_first(p_core_norm, o_core)
            trail = p_trail if p_trail else (o_trail if o_trail in (".", "?", "!", ",", ":", ";") else "")
            return f"{p_lead}{fixed}{trail}"
        return p_tok

    # len(of) == len(pf) and pf != of
    ratio = SequenceMatcher(None, pf, of).ratio()
    if ratio >= 0.65 and (_bad(p_core_norm) or _phon_suspect(p_core_norm)) and not _phon_suspect(o_core):
        fixed = _tr_cap_first(p_core_norm, o_core)
        return f"{p_lead}{fixed}{p_trail}"
    return p_tok


def reconcile_visual_line(
    pdf_text: str,
    ocr_text: str,
    sup_tokens: set[str] | frozenset[str] = frozenset(),
) -> str:
    """Reconcile a PDF visual line with its single-line OCR, healing dropped letters while protecting diacritics and superscripts."""
    oc = _norm_ocr(ocr_text).strip()
    if not oc or not pdf_text.strip():
        return pdf_text
    raw_tokens = pdf_text.split()
    ow = [w for w in oc.split() if any(c.isalnum() for c in w)]
    alnum_pos = [i for i, w in enumerate(raw_tokens) if any(c.isalnum() for c in w)]
    pw = [raw_tokens[i] for i in alnum_pos]
    if not pw or not ow:
        return pdf_text
    punct_before: dict[int, list[str]] = defaultdict(list)
    cur_slot = 0
    for idx_rt, rt in enumerate(raw_tokens):
        if cur_slot < len(alnum_pos) and idx_rt == alnum_pos[cur_slot]:
            cur_slot += 1
        else:
            punct_before[cur_slot].append(rt)

    p_folds = [_ascii_fold(_split_punct_sup(w, sup_tokens)[1]) or w for w in pw]
    o_folds = [_ascii_fold(_split_punct_sup(w, frozenset())[1]) or w for w in ow]
    out_words: list[str] = []

    def _emit_p(p_idx: int, word_val: str | None) -> None:
        if p_idx in punct_before:
            out_words.extend(punct_before[p_idx])
        if word_val is not None:
            out_words.append(word_val)

    def _try_merge_two(w1: str, w2: str, target_o: str) -> str | None:
        if _has_foreign_letters(target_o) or _bad(target_o):
            return None
        l1, c1, _ = _split_punct_sup(w1, sup_tokens)
        _, c2, t2 = _split_punct_sup(w2, sup_tokens)
        _, co, to = _split_punct_sup(target_o.replace("’", "'"), frozenset())
        jf = _ascii_fold(c1 + c2)
        of = _ascii_fold(co)
        if not jf or not of or len(of) < len(jf) or len(of) - len(jf) > 5:
            return None
        if jf == of or _is_subseq(jf, of) or SequenceMatcher(None, jf, of).ratio() >= 0.68:
            trail = t2 if t2 else to
            return f"{l1}{co}{trail}"
        return None

    for tag, i1, i2, j1, j2 in SequenceMatcher(None, p_folds, o_folds, autojunk=False).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                _emit_p(i1 + k, _reconcile_word_pair(pw[i1 + k], ow[j1 + k], sup_tokens))
        elif tag == "delete":
            for p_k in range(i1, i2):
                _emit_p(p_k, pw[p_k])
        elif tag == "insert":
            # Keep short functional word dropped completely from PDF only if clean
            for w_ins in ow[j1:j2]:
                if len(w_ins) <= 4 and w_ins.isalpha() and not _has_foreign_letters(w_ins) and w_ins.lower() in _COMMON_SHORT_WORDS:
                    out_words.append(w_ins)
        elif tag == "replace":
            p_chunk = pw[i1:i2]
            o_chunk = ow[j1:j2]
            if len(p_chunk) == len(o_chunk):
                for k_c, (p_w, o_w) in enumerate(zip(p_chunk, o_chunk)):
                    _emit_p(i1 + k_c, _reconcile_word_pair(p_w, o_w, sup_tokens))
            elif len(p_chunk) == 2 * len(o_chunk):
                merged_all: list[str] = []
                ok_all = True
                for idx_o, o_w in enumerate(o_chunk):
                    m_res = _try_merge_two(p_chunk[2 * idx_o], p_chunk[2 * idx_o + 1], o_w)
                    if m_res is None:
                        ok_all = False
                        break
                    merged_all.append(m_res)
                if ok_all:
                    for idx_o, m_val in enumerate(merged_all):
                        _emit_p(i1 + 2 * idx_o, m_val)
                        _emit_p(i1 + 2 * idx_o + 1, None)
                else:
                    for k_c, p_w in enumerate(p_chunk):
                        _emit_p(i1 + k_c, p_w)
            else:
                # Greedy scan with adjacent 2->1 merge + 1->1 match
                pi_c, oi_c = 0, 0
                while pi_c < len(p_chunk):
                    if pi_c + 1 < len(p_chunk) and oi_c < len(o_chunk):
                        m2 = _try_merge_two(p_chunk[pi_c], p_chunk[pi_c + 1], o_chunk[oi_c])
                        if m2 is not None:
                            _emit_p(i1 + pi_c, m2)
                            _emit_p(i1 + pi_c + 1, None)
                            pi_c += 2
                            oi_c += 1
                            continue
                    if oi_c < len(o_chunk):
                        pf_c = _ascii_fold(_split_punct_sup(p_chunk[pi_c], sup_tokens)[1])
                        of_c = _ascii_fold(_split_punct_sup(o_chunk[oi_c], frozenset())[1])
                        if pf_c and of_c and SequenceMatcher(None, pf_c, of_c).ratio() >= 0.50:
                            _emit_p(i1 + pi_c, _reconcile_word_pair(p_chunk[pi_c], o_chunk[oi_c], sup_tokens))
                            pi_c += 1
                            oi_c += 1
                            continue
                    _emit_p(i1 + pi_c, p_chunk[pi_c])
                    pi_c += 1

    if len(pw) in punct_before:
        out_words.extend(punct_before[len(pw)])
    return " ".join(out_words)


def _font_name(tp, idx, buf):
    buf[0] = b"\x00"
    pdfium_raw.FPDFText_GetFontInfo(tp, idx, buf, 128, None)
    return buf.value.decode("latin1", "ignore")


def _scan_pdf(pdf_path):
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        return _scan_pdf_open(pdf)
    finally:
        gc.collect()
        pdf.close()


def _scan_pdf_open(pdf):
    buf = ctypes.create_string_buffer(128)
    raw_lines, font_counts = [], Counter()

    for pi in range(len(pdf)):
        page = None
        tp = None
        try:
            page = pdf[pi]
            tp = page.get_textpage()
            W, H = page.get_size()
            n_chars = tp.count_chars()
            full_txt = tp.get_text_range(0, n_chars) if n_chars else ""
            fast_txt = len(full_txt) == n_chars
            cur: list[tuple[str, tuple[float, float, float, float], str]] = []
            prev_ym: float | None = None
            for i in range(n_chars):
                ch = full_txt[i] if fast_txt else tp.get_text_range(i, 1)
                if ch in "\r\n":
                    if cur:
                        raw_lines.append((pi, W, H, cur))
                        for fn in {c[2] for c in cur if c[0] != " " and c[2]}:
                            font_counts[fn] += 1
                        cur = []
                        prev_ym = None
                    continue
                if ch in ("\x02", "\ufffe", "\u00ad"):
                    ch = "-"
                elif ch == "\u00a0":
                    ch = " "
                bx = tp.get_charbox(i)
                if not ch.isspace() and bx[2] > bx[0]:
                    ym = 0.5 * (bx[1] + bx[3])
                    if prev_ym is not None and abs(ym - prev_ym) > 6.0 and cur:
                        raw_lines.append((pi, W, H, cur))
                        for fn in {c[2] for c in cur if c[0] != " " and c[2]}:
                            font_counts[fn] += 1
                        cur = []
                    prev_ym = ym
                cur.append((ch, bx, _font_name(tp, i, buf)))
            if cur:
                raw_lines.append((pi, W, H, cur))
                for fn in {c[2] for c in cur if c[0] != " " and c[2]}:
                    font_counts[fn] += 1
        finally:
            tp = None
            page = None

    page_boxes = defaultdict(list)
    for pi, _, _, cur in raw_lines:
        ns = [b for ch, b, _ in cur if ch != " " and b[2] > b[0]]
        if ns:
            page_boxes[pi].append((min(b[0] for b in ns), min(b[1] for b in ns), max(b[2] for b in ns), max(b[3] for b in ns)))

    rare_fonts = {fn for fn, cnt in font_counts.items() if fn and cnt <= _RARE_MAX_LINES}
    jobs = []
    for pi, W, H, cur in raw_lines:
        raw = "".join(ch for ch, _, _ in cur)
        norm = _norm_pdf(raw)
        non_space = [(ch, b, fn) for ch, b, fn in cur if ch != " " and b[2] > b[0]]
        if not non_space:
            continue

        char_to_word, word_idx, in_space = [], 0, True
        for ch, _, _ in cur:
            if ch.isspace():
                in_space, char_to_word = True, char_to_word + [-1]
            else:
                if in_space and char_to_word and max(char_to_word) >= 0:
                    word_idx += 1
                in_space = False
                char_to_word.append(word_idx)

        words = norm.split()
        bad_words = {_core(w) for w in words if _bad(w) or w in ("1", "ı")}
        prev_rb, run, run_words, n_boxes = None, [], set(), 0
        for (ch, b, _), wi in zip(cur, char_to_word):
            if wi < 0 or b[2] <= b[0]:
                if len(run) > 1 and ("".join(run) in _FAKE_BOX or not "".join(run).isalpha()):
                    for rw in run_words:
                        if rw < len(words):
                            bad_words.add(_core(words[rw]))
                prev_rb, run, run_words = None, [], set()
                continue
            rb = (round(b[0], 1), round(b[1], 1), round(b[2], 1), round(b[3], 1))
            if rb == prev_rb:
                run.append(ch)
                run_words.add(wi)
            else:
                if len(run) > 1 and ("".join(run) in _FAKE_BOX or not "".join(run).isalpha()):
                    for rw in run_words:
                        if rw < len(words):
                            bad_words.add(_core(words[rw]))
                n_boxes += 1
                prev_rb, run, run_words = rb, [ch], {wi}
        if len(run) > 1 and ("".join(run) in _FAKE_BOX or not "".join(run).isalpha()):
            for rw in run_words:
                if rw < len(words):
                    bad_words.add(_core(words[rw]))

        rare = sum(fn in rare_fonts for _, _, fn in non_space) >= 0.5 * len(non_space)
        if not bad_words and not rare:
            continue

        x0 = min(b[0] for _, b, _ in non_space)
        y0 = min(b[1] for _, b, _ in non_space)
        x1 = max(b[2] for _, b, _ in non_space)
        y1 = max(b[3] for _, b, _ in non_space)
        yc = 0.5 * (y0 + y1)
        gap_above = min(
            (oy0 - y1 for ox0, oy0, ox1, oy1 in page_boxes[pi]
             if ox1 >= x0 - 3.0 and ox0 <= x1 + 3.0 and 0.5 * (oy0 + oy1) > yc + 2.0 and oy0 >= y1 - 0.5),
            default=10.0,
        )
        gap_below = min(
            (y0 - oy1 for ox0, oy0, ox1, oy1 in page_boxes[pi]
             if ox1 >= x0 - 3.0 and ox0 <= x1 + 3.0 and 0.5 * (oy0 + oy1) < yc - 2.0 and oy1 <= y0 + 0.5),
            default=10.0,
        )
        pad_x = 3.0
        pad_top = max(1.5, min(4.0, 0.42 * gap_above))
        pad_bot = max(1.5, min(3.5, 0.42 * gap_below))
        crop = (max(0.0, x0 - pad_x), max(0.0, y0 - pad_bot), max(0.0, W - (x1 + pad_x)), max(0.0, H - (y1 + pad_top)))
        if min(x1 - x0, y1 - y0) < 1 or crop[0] + crop[2] >= W - 0.5 or crop[1] + crop[3] >= H - 0.5:
            continue
        jobs.append(LineJob(raw, norm, pi, crop, n_boxes, rare, frozenset(filter(None, bad_words))))
    return jobs


def _effective_cpus() -> int:
    try:
        q, p = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if q != "max":
            return max(1, min(os.cpu_count() or 4, math.ceil(int(q) / int(p))))
    except Exception:
        pass
    return max(1, min(16, os.cpu_count() or 4))


def _load_onnx():
    global _ONNX_STATE
    if _ONNX_STATE is None:
        from huggingface_hub import hf_hub_download
        import onnxruntime as ort

        model_path = hf_hub_download(_MODEL_REPO, "inference.onnx", revision=_MODEL_COMMIT)
        cfg_path = hf_hub_download(_MODEL_REPO, "inference.yml", revision=_MODEL_COMMIT)
        cfg = yaml.safe_load(Path(cfg_path).read_text(encoding="utf-8"))
        chars = list(cfg["PostProcess"]["character_dict"])
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(model_path, sess_options=opts, providers=["CPUExecutionProvider"])
        out_classes = sess.get_outputs()[0].shape[-1]
        vocab = [""] + chars + ([" "] if not isinstance(out_classes, int) or out_classes > len(chars) + 1 else [])
        _ONNX_STATE = (sess, sess.get_inputs()[0].name, vocab)
    return _ONNX_STATE


def _onnx_recognize(images, batch_size=8):
    if not images:
        return []
    sess, in_name, vocab = _load_onnx()
    order = sorted(range(len(images)), key=lambda i: images[i].width / max(1, images[i].height))
    results = [("", 0.0)] * len(images)
    chunks = [order[s : s + batch_size] for s in range(0, len(order), batch_size)]

    def _run_batch(idxs: list[int]) -> list[tuple[int, str, float]]:
        resized, max_w = [], 48
        for i in idxs:
            im = images[i]
            w = max(16, min(2800, int(math.ceil(48.0 * im.width / max(1, im.height)))))
            max_w = max(max_w, w)
            arr = (np.asarray(im.resize((w, 48), Image.BILINEAR), dtype=np.float32)[:, :, ::-1] / 127.5) - 1.0
            resized.append(arr.transpose(2, 0, 1))
        batch = np.zeros((len(idxs), 3, 48, max_w), dtype=np.float32)
        for bi, chw in enumerate(resized):
            batch[bi, :, :, : chw.shape[2]] = chw
        probs = sess.run(None, {in_name: batch})[0]
        if probs.min() < 0.0 or probs.max() > 1.001:
            e = np.exp(probs - probs.max(axis=-1, keepdims=True))
            probs = e / e.sum(axis=-1, keepdims=True)
        cls_ids, cls_p = probs.argmax(axis=-1), probs.max(axis=-1)
        batch_out: list[tuple[int, str, float]] = []
        for bi, orig_i in enumerate(idxs):
            chars, confs, prev = [], [], 0
            for cid, cp in zip(cls_ids[bi], cls_p[bi]):
                cid = int(cid)
                if cid != 0 and cid != prev and cid < len(vocab):
                    chars.append(vocab[cid])
                    confs.append(float(cp))
                prev = cid
            text = re.sub(r"\s+", " ", "".join(chars)).strip()
            batch_out.append((orig_i, text, float(np.mean(confs)) if confs else 0.0))
        return batch_out

    if len(chunks) == 1:
        for orig_i, txt, conf in _run_batch(chunks[0]):
            results[orig_i] = (txt, conf)
    else:
        with ThreadPoolExecutor(max_workers=min(len(chunks), _effective_cpus())) as ex:
            for batch_out in ex.map(_run_batch, chunks):
                for orig_i, txt, conf in batch_out:
                    results[orig_i] = (txt, conf)
    return results


def _pdf_cache_path(pdf_path: str | Path) -> Path:
    p = Path(pdf_path).resolve()
    st = p.stat()
    fp = hashlib.sha1(f"{p}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:12]
    return Path(f"/tmp/glyph_repair_{fp}.json")


def _probe_clearscan_corruption(pdf_path: str | Path) -> bool:
    """Detect silent ClearScan glyph-drop corruption on embedded PDF text layers."""
    p = Path(pdf_path)
    if not p.is_file():
        return False
    resolved = str(p.resolve())
    st = p.stat()
    memo_key = (resolved, st.st_mtime_ns, st.st_size)
    if memo_key in _PROBE_MEMO:
        return _PROBE_MEMO[memo_key]

    cpath = _pdf_cache_path(p)
    if cpath.exists():
        try:
            cdata = json.loads(cpath.read_text(encoding="utf-8"))
            if "__clearscan_corrupt__" in cdata:
                res = bool(cdata["__clearscan_corrupt__"])
                _PROBE_MEMO[memo_key] = res
                return res
        except Exception:
            pass

    pdf = pdfium.PdfDocument(resolved)
    try:
        n_pages = len(pdf)
        start_p = min(max(0, n_pages // 10), max(0, n_pages - 1))
        end_p = max(start_p + 1, n_pages - max(1, n_pages // 20))
        step = max(1, (end_p - start_p) // 12)
        sampled_crops: list[tuple[str, Image.Image]] = []
        scale = 2.8

        for pi in range(start_p, end_p, step):
            if len(sampled_crops) >= 24:
                break
            page = None
            tp = None
            try:
                page = pdf[pi]
                w, h = page.get_size()
                tp = page.get_textpage()
                nc = tp.count_chars()
                if nc <= 0:
                    continue
                segs = _extract_visual_segments(tp, tp.get_text_range(0, nc))
                cands = [
                    (x0, y0, x1, y1, txt)
                    for x0, y0, x1, y1, txt, _, _ in segs
                    if 28 <= len(txt) <= 75
                    and 0.15 * h < 0.5 * (y0 + y1) < 0.85 * h
                    and sum(c.isalpha() for c in txt) >= 18
                    and not txt.isupper()
                ]
                if not cands:
                    continue
                picked = [cands[len(cands) // 3]]
                if len(cands) >= 6:
                    picked.append(cands[(2 * len(cands)) // 3])
                arr = page.render(scale=scale).to_numpy()[:, :, ::-1]
                hp, wp = arr.shape[:2]
                for x0, y0, x1, y1, txt in picked:
                    r0 = max(0, int((h - y1 - 2.5) * scale))
                    r1 = min(hp, int((h - y0 + 2.5) * scale))
                    c0 = max(0, int((x0 - 3.0) * scale))
                    c1 = min(wp, int((x1 + 3.0) * scale))
                    if r1 - r0 >= 6 and c1 - c0 >= 16:
                        sampled_crops.append((txt, Image.fromarray(arr[r0:r1, c0:c1])))
            finally:
                tp = None
                page = None

        if not sampled_crops:
            _PROBE_MEMO[memo_key] = False
            return False

        ocr_res = _onnx_recognize([im for _, im in sampled_crops], batch_size=8)
        high_conf = 0
        corrupt = 0
        for (pdf_ln, _), (ocr_ln, conf) in zip(sampled_crops, ocr_res):
            if conf < 0.90 or not ocr_ln:
                continue
            high_conf += 1
            rec = reconcile_visual_line(pdf_ln, ocr_ln)
            pw = pdf_ln.split()
            rw = rec.split()
            line_corrupt = any(_bad(w) for w in pw)
            if not line_corrupt and rec != pdf_ln:
                for p_t, r_t in zip(pw, rw) if len(pw) == len(rw) else ():
                    pf, rf = _ascii_fold(_core(p_t)), _ascii_fold(_core(r_t))
                    if len(rf) > len(pf) and _is_subseq(pf, rf):
                        line_corrupt = True
                        break
                if not line_corrupt and len(rw) < len(pw):
                    line_corrupt = True
            if line_corrupt:
                corrupt += 1

        is_corrupt = high_conf >= 6 and (corrupt / high_conf) >= 0.12
        _PROBE_MEMO[memo_key] = is_corrupt
        return is_corrupt
    finally:
        gc.collect()
        pdf.close()


def _needs_surya(job, text, conf):
    if not text or conf < 0.88:
        return True
    clean = _norm_ocr(text)
    ns_ocr = len(re.sub(r"\s+", "", clean))
    if not (0.65 * job.n_boxes <= ns_ocr <= 1.45 * job.n_boxes):
        return True
    if _has_foreign_letters(clean) or any(_bad(w) for w in clean.split()):
        return True
    return SequenceMatcher(None, job.norm.casefold(), clean.casefold()).ratio() < (0.48 if job.rare_font else 0.76)


def _recognize_jobs(pdf_path, jobs):
    cache = json.loads(_CACHE.read_text()) if _CACHE.exists() else {}
    keys = [
        hashlib.sha1(f"{j.raw}|{tuple(round(c, 1) for c in j.crop_box)}".encode()).hexdigest()
        for j in jobs
    ]
    migrated = False
    for j, k in zip(jobs, keys):
        if k not in cache:
            lk = hashlib.sha1(j.raw.encode()).hexdigest()
            if lk in cache and _valid_line_ocr(j, _norm_ocr(cache[lk])):
                cache[k] = cache[lk]
                migrated = True
    if migrated:
        _CACHE.write_text(json.dumps(cache, ensure_ascii=False))
    miss_idx = [
        i for i, k in enumerate(keys)
        if k not in cache or (_has_foreign_letters(cache[k]) and f"{k}:s" not in cache)
    ]
    if miss_idx:
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            miss_imgs = [pdf[jobs[i].page_idx].render(scale=4, crop=jobs[i].crop_box).to_pil().convert("RGB") for i in miss_idx]
            onnx_res = _onnx_recognize(miss_imgs)
            surya_todo = []
            for i, (txt, conf) in zip(miss_idx, onnx_res):
                if _needs_surya(jobs[i], txt, conf):
                    surya_todo.append((i, pdf[jobs[i].page_idx].render(scale=5, crop=jobs[i].crop_box).to_pil().convert("RGB")))
                else:
                    cache[keys[i]] = txt
            if len(surya_todo) < len(miss_idx):
                _CACHE.write_text(json.dumps(cache, ensure_ascii=False))
            if surya_todo:
                import torch
                from surya.foundation import FoundationPredictor
                from surya.recognition import RecognitionPredictor

                torch.set_num_threads(_effective_cpus())
                rec = RecognitionPredictor(FoundationPredictor())
                for s in range(0, len(surya_todo), 16):
                    chunk = surya_todo[s : s + 16]
                    preds = rec([im for _, im in chunk], bboxes=[[[0, 0, im.width, im.height]] for _, im in chunk])
                    for (i, _), pred in zip(chunk, preds):
                        cache[keys[i]] = " ".join(ln.text for ln in pred.text_lines).strip()
                        cache[f"{keys[i]}:s"] = "1"
                    _CACHE.write_text(json.dumps(cache, ensure_ascii=False))
            _CACHE.write_text(json.dumps(cache, ensure_ascii=False))
        finally:
            gc.collect()
            pdf.close()
    return [_norm_ocr(cache[k]) for k in keys]


def _valid_line_ocr(job, ocr_clean):
    ns_ocr = re.sub(r"\s+", "", ocr_clean)
    if not ns_ocr or not (0.65 * job.n_boxes <= len(ns_ocr) <= 1.55 * job.n_boxes):
        return False
    if _has_foreign_letters(ocr_clean) or any(_bad(w) for w in ocr_clean.split()):
        return False
    ns_src = re.sub(r"\s+", "", job.norm)
    r = SequenceMatcher(None, ns_src.casefold(), ns_ocr.casefold()).ratio()
    return r >= (0.50 if job.rare_font else 0.68)


def _replace_standalone_lines(md, line_map):
    clean_map = {
        k: v for k, v in line_map.items()
        if v and not _has_foreign_letters(v) and not any(_bad(w) for w in v.split())
    }
    fold_map = {_ascii_fold(k): v for k, v in clean_map.items() if _ascii_fold(k)}
    fold_case = {(_ascii_fold(k), v.isupper()): v for k, v in clean_map.items() if _ascii_fold(k)}
    val_folds = [(_ascii_fold(v), v) for v in dict.fromkeys(clean_map.values()) if len(_ascii_fold(v)) >= 12]
    bad_circ_re = re.compile(r"Î[BCDFGHIJKLMPRTUVYZÇĞŞ]")

    def _lookup(body: str) -> str | None:
        if body in clean_map:
            return clean_map[body]
        af = _ascii_fold(body)
        if not af:
            return None
        has_bad_circ = bool(bad_circ_re.search(body))
        cand = fold_case.get((af, body.isupper())) or fold_map.get(af)
        if cand:
            if _has_foreign_letters(body) or has_bad_circ or len(_ascii_fold(cand)) > len(af) or body != cand:
                if _ascii_fold(cand) != af or _has_foreign_letters(body) or has_bad_circ or any(c in cand for c in "ÂâÎîÛû"):
                    return cand.replace("Î", "İ") if bad_circ_re.search(cand) else cand
        if has_bad_circ and body.isupper():
            return body.replace("Î", "İ")
        # Dropped initial decorative letter on cover/display heading (e.g. ASAN ÂLİ YÜCEL... -> HASAN ÂLİ YÜCEL...)
        if len(af) >= 14:
            for vf, v_txt in val_folds:
                if len(vf) == len(af) + 1 and vf[1:] == af and v_txt.isupper() == body.isupper():
                    return v_txt
        return None

    applied, out_lines = {}, []
    for line in md.splitlines():
        m_head = re.match(r"^(#{1,6}\s+)(.+?)(\s*)$", line)
        m_cell = re.match(r"^(\|\s*)([^|]+?)(\s*\|\s*[^|]*\|)$", line)
        if m_head:
            body = m_head.group(2).strip()
            repl = _lookup(body)
            if repl and repl != body:
                applied[body] = repl
                line = f"{m_head.group(1)}{repl}{m_head.group(3)}"
        elif m_cell:
            body = m_cell.group(2).strip()
            repl = _lookup(body)
            if repl and repl != body:
                applied[body] = repl
                line = f"{m_cell.group(1)}{repl}{m_cell.group(3)}"
        else:
            m_plain = re.match(r"^([ \t]*)(.+?)([ \t]*)$", line)
            if m_plain:
                lead_ws, body, trail_ws = m_plain.groups()
                if len(body) <= 80 and body.isupper():
                    repl = _lookup(body)
                    if repl and repl != body:
                        applied[body] = repl
                        line = f"{lead_ws}{repl}{trail_ws}"
        out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if md.endswith("\n") else ""), applied


def _pair(src, ocr, bad_words):
    sw, dw = src.split(), ocr.split()
    found = {}
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, sw, dw).get_opcodes():
        if tag != "replace" or j2 <= j1:
            continue
        srcs, dsts = sw[i1:i2], dw[j1:j2]
        if not any(_repairable(s, bad_words) for s in srcs):
            continue
        scores = sorted(((_alike(s, d), si, di) for si, s in enumerate(srcs) for di, d in enumerate(dsts)), reverse=True)
        used_s, used_d, chosen = set(), set(), {}
        for score, si, di in scores:
            floor = 0.25 if "\ufffd" in srcs[si] else 0.45
            if si in used_s or di in used_d or score < floor:
                continue
            used_s.add(si)
            used_d.add(di)
            chunk = dsts[di]
            if di + 1 < len(dsts) and _SUP.fullmatch(dsts[di + 1].strip()):
                chunk += dsts[di + 1]
            chosen[si] = chunk
        for si, raw in enumerate(srcs):
            if si not in chosen or not _repairable(raw, bad_words):
                continue
            good = _accept(raw, chosen[si])
            if good:
                found[_core(raw)] = good
    return found


def _context_phrases(sw, dw):
    phrases = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, sw, dw).get_opcodes():
        if tag != "replace" or i2 - i1 != 1 or j2 - j1 != 1:
            continue
        a, b = sw[i1], dw[j1]
        ca, cb = _core(a), _tidy(a, b)
        if (
            a == b
            or _bad(a)
            or "\ufffd" in a
            or _bad(b)
            or _has_foreign_letters(b)
            or re.search(r"[A-Za-zÇĞİÖŞÜçğıöşüİı]\d+$", a.strip(_EDGE))
            or not _ok(ca, cb)
        ):
            continue
        if "-" not in a:
            if ("ı" in ca and "i" in cb and cb.count("ı") < ca.count("ı")) or ("İ" in ca and cb.count("İ") < ca.count("İ")):
                continue
            if ("'" in a and "'" not in b) or (ca.isalpha() and len(cb) < len(ca) and not ("rn" in ca and ca[0].isupper())):
                continue
            if "rn" in ca and ca.islower() and "rn" not in cb:
                continue
        if i1 > 0 and j1 > 0 and sw[i1 - 1] == dw[j1 - 1]:
            phrases.append((f"{sw[i1 - 1]} {a}", f"{dw[j1 - 1]} {b}"))
        elif i1 + 1 < len(sw) and j1 + 1 < len(dw) and sw[i1 + 1] == dw[j1 + 1]:
            phrases.append((f"{a} {sw[i1 + 1]}", f"{b} {dw[j1 + 1]}"))
    return phrases


def _flat(text):
    return text.replace("-", "")


def _apply_one(md, bad, good):
    def boundary(token):
        return rf"(?<!\w){re.escape(token)}(?!\w)"

    def sub(token, repl, text):
        return re.sub(boundary(token), lambda _m: repl, text)

    if "\ufffd" in bad and bad in md:
        return md.replace(bad, good, 1)
    if re.search(boundary(bad), md):
        return sub(bad, good, md)
    escaped = bad.replace("*", r"\*").replace("_", r"\_")
    if escaped != bad and re.search(boundary(escaped), md):
        return sub(escaped, good, md)
    flat_bad, flat_good = _flat(bad), _flat(good)
    if flat_bad != bad and flat_bad != flat_good and re.search(boundary(flat_bad), md):
        return sub(flat_bad, flat_good, md)
    src_parts, dst_parts = bad.split("-"), good.split("-")
    if len(src_parts) == len(dst_parts) > 1:
        for src_part, dst_part in zip(src_parts, dst_parts):
            if src_part != dst_part and _bad(src_part) and re.search(boundary(src_part), md):
                md = sub(src_part, dst_part, md)
    return md


def _fffd_patches(src, dst):
    patches = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, src, dst).get_opcodes():
        if tag == "replace" and "\ufffd" in src[i1:i2] and dst[j1:j2]:
            patches.append((src[i1:i2], dst[j1:j2]))
    return patches


def _restore_pdf_clean_context(md, jobs, applied):
    needs = {
        tok for tok in md.split()
        if _has_foreign_letters(tok) or re.search(r"[A-Za-zÇĞİÖŞÜçğıöşü]{3,}ı\d+$", tok.strip(_EDGE))
    }
    if not needs:
        return md
    for job in jobs:
        sw = job.norm.split()
        for i, src_w in enumerate(sw):
            if _bad(src_w) or _has_foreign_letters(src_w) or "\ufffd" in src_w:
                continue
            for bad_tok in list(needs):
                both_br = bad_tok.startswith("[") and src_w.startswith("[")
                sim = SequenceMatcher(None, _ascii_fold(bad_tok), _ascii_fold(src_w)).ratio()
                if not both_br and sim < 0.70:
                    continue
                if i > 0 and f"{sw[i - 1]} {bad_tok}" in md:
                    md = md.replace(f"{sw[i - 1]} {bad_tok}", f"{sw[i - 1]} {src_w}", 1)
                    applied[f"{sw[i - 1]} {bad_tok}"] = f"{sw[i - 1]} {src_w}"
                    needs.discard(bad_tok)
                elif i + 1 < len(sw) and f"{bad_tok} {sw[i + 1]}" in md:
                    md = md.replace(f"{bad_tok} {sw[i + 1]}", f"{src_w} {sw[i + 1]}", 1)
                    applied[f"{bad_tok} {sw[i + 1]}"] = f"{src_w} {sw[i + 1]}"
                    needs.discard(bad_tok)
    return md


def _splice_markdown(md, jobs, ocrs):
    line_map = {}
    for job, ocr in zip(jobs, ocrs):
        oc = _norm_ocr(ocr)
        if job.rare_font and _valid_line_ocr(job, oc):
            line_map[job.norm.strip()] = oc.strip()

    out, applied = _replace_standalone_lines(md, line_map)
    out = _restore_pdf_clean_context(out, jobs, applied)
    votes, phrase_votes = defaultdict(Counter), defaultdict(Counter)
    unresolved = []

    for job, ocr in zip(jobs, ocrs):
        oc = _norm_ocr(ocr)
        src = job.norm
        if len(oc) < len(src) * 0.4:
            unresolved.extend(w for w in src.split() if _repairable(w, job.bad_words))
            continue
        if SequenceMatcher(None, src, oc).ratio() < 0.72:
            unresolved.extend(w for w in src.split() if _repairable(w, job.bad_words))
            continue
        for k, v in _pair(src, oc, job.bad_words).items():
            votes[k][v] += 1
        if SequenceMatcher(None, src, oc).ratio() >= 0.80:
            for pb, pg in _context_phrases(src.split(), oc.split()):
                phrase_votes[pb][pg] += 1

    for pb, ctr in phrase_votes.items():
        pg, _ = ctr.most_common(1)[0]
        if len(ctr) == 1 and pb in out:
            nxt = out.replace(pb, pg, 1)
            if nxt != out:
                applied[pb] = pg
                out = nxt

    replaced, conflicts = {}, []
    for bad, ctr in votes.items():
        good, _ = ctr.most_common(1)[0]
        if len(ctr) == 1:
            replaced[bad] = good
        else:
            conflicts.append(bad)

    for bad, good in sorted(replaced.items(), key=lambda kv: -len(kv[0])):
        nxt = _apply_one(out, bad, good)
        if nxt != out:
            applied[bad] = good
            out = nxt

    for job, ocr in zip(jobs, ocrs):
        if "\ufffd" not in job.norm:
            continue
        oc = _norm_ocr(ocr)
        if SequenceMatcher(None, job.norm, oc).ratio() < 0.72:
            continue
        for bad, good in _fffd_patches(job.norm, oc):
            if bad in out and good and not _has_foreign_letters(good) and not any(_bad(w) for w in good.split()):
                out = out.replace(bad, good, 1)
                applied[bad] = good

    unresolved = sorted({w for w in unresolved if _core(w) not in applied and w in md})
    return out, applied, unresolved + [w for w in conflicts if w in md]


class _ClearScanCrop(NamedTuple):
    page_idx: int
    line_idx: int
    w_start: int
    w_end: int
    src_text: str
    bbox: tuple[float, float, float, float]  # (x0, y0, x1, y1) in PDF points
    is_display: bool


def _extract_sup_tokens(tp: pdfium.PdfTextPage, full_txt: str, a_ci: int, b_ci: int) -> frozenset[str]:
    heights: list[float] = []
    y0s: list[float] = []
    for k in range(a_ci, b_ci):
        ch = full_txt[k]
        if ch.isalpha():
            bx = tp.get_charbox(k, loose=False)
            if bx[3] > bx[1]:
                heights.append(bx[3] - bx[1])
                y0s.append(bx[1])
    if len(heights) < 3:
        return frozenset()
    med_h = median(heights)
    med_y0 = median(y0s)
    sups: set[str] = set()
    cur_sup: list[str] = []
    for k in range(a_ci, b_ci):
        ch = full_txt[k]
        if ch.isdigit() or ch in "*†‡§":
            bx = tp.get_charbox(k, loose=False)
            ch_h = bx[3] - bx[1]
            if ch_h > 0 and (ch_h < 0.80 * med_h or bx[1] > med_y0 + 0.16 * med_h):
                cur_sup.append(ch)
                continue
        if cur_sup:
            sups.add("".join(cur_sup))
            cur_sup = []
    if cur_sup:
        sups.add("".join(cur_sup))
    return frozenset(sups)


def _repair_clearscan_markdown(pdf_path: str | Path, markdown: str) -> tuple[str, RepairReport]:
    layout = extract_book_layout(pdf_path)
    toc_set = set(layout.toc_pages) if layout else set()
    imprint_end = layout.imprint_end_page if layout else 3

    cpath = _pdf_cache_path(pdf_path)
    cache: dict[str, str] = {}
    if cpath.exists():
        try:
            cache = json.loads(cpath.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    cache["__clearscan_corrupt__"] = True

    pdf = pdfium.PdfDocument(str(Path(pdf_path).resolve()))
    try:
        n_pages = len(pdf)
        # 1. Canonical per-char normalized width across sampled pages
        w_samples: dict[str, list[float]] = defaultdict(list)
        step = max(1, n_pages // 25)
        for pi in range(0, n_pages, step):
            pg = None
            tp = None
            try:
                pg = pdf[pi]
                tp = pg.get_textpage()
                nc = tp.count_chars()
                txt = tp.get_text_range(0, nc) if nc else ""
                for i, ch in enumerate(txt):
                    if ch.isalpha():
                        b = tp.get_charbox(i, loose=False)
                        lb = tp.get_charbox(i, loose=True)
                        lh = lb[3] - lb[1]
                        if lh > 4.0 and b[2] > b[0]:
                            w_samples[ch].append((b[2] - b[0]) / lh)
            finally:
                tp = None
                pg = None
        med_w = {ch: median(vs) for ch, vs in w_samples.items() if len(vs) >= 8}

        # 2. Extract visual lines + suspect spans
        page_dims: list[tuple[float, float]] = []
        visual_lines: list[tuple[int, str, frozenset[str], bool]] = []  # (pi, txt, sup_tokens, is_display)
        crops: list[_ClearScanCrop] = []

        for pi in range(n_pages):
            pg = None
            tp = None
            try:
                pg = pdf[pi]
                w, h = pg.get_size()
                page_dims.append((w, h))
                tp = pg.get_textpage()
                nc = tp.count_chars()
                if nc <= 0:
                    continue
                full_txt = tp.get_text_range(0, nc)
                segs = _extract_visual_segments(tp, full_txt)
                for si, (x0, y0, x1, y1, stxt, a_ci, b_ci) in enumerate(segs):
                    if x1 - x0 < 2.0 or y1 - y0 < 2.0:
                        continue
                    sup_toks = _extract_sup_tokens(tp, full_txt, a_ci, b_ci)
                    is_front_or_toc = pi <= imprint_end + 1 or pi in toc_set
                    gap_below = (y0 - segs[si + 1][3]) / max(1.0, h) if si + 1 < len(segs) else 0.05
                    is_disp = (
                        is_front_or_toc
                        or stxt.isupper()
                        or (len(stxt) <= 52 and gap_below >= 0.020)
                    )
                    line_idx = len(visual_lines)
                    visual_lines.append((pi, stxt, sup_toks, is_disp))

                    if is_disp or "\ufffd" in stxt:
                        crops.append(_ClearScanCrop(pi, line_idx, 0, len(stxt.split()), stxt, (x0, y0, x1, y1), True))
                        continue

                    raw_sub = full_txt[a_ci:b_ci].replace("\ufffe", "-").replace("\x02", "-").replace("\u00ad", "-")
                    lead_trim = len(raw_sub) - len(raw_sub.lstrip())
                    w_matches = list(re.finditer(r"\S+", stxt.rstrip("-")))
                    if not w_matches:
                        continue

                    suspect_wis: list[int] = []
                    word_char_ranges: list[tuple[int, int]] = []
                    for wi, wm in enumerate(w_matches):
                        w_str = wm.group(0)
                        s_ci = max(a_ci, min(b_ci - 1, a_ci + lead_trim + wm.start()))
                        e_ci = max(s_ci + 1, min(b_ci, a_ci + lead_trim + wm.end()))
                        word_char_ranges.append((s_ci, e_ci))
                        _, w_core, _ = _split_punct_sup(w_str, sup_toks)
                        is_sus = _phon_suspect(w_core) if w_core else False
                        if not is_sus:
                            for k in range(s_ci, e_ci):
                                ch = full_txt[k]
                                if ch in med_w:
                                    b = tp.get_charbox(k, loose=False)
                                    lb = tp.get_charbox(k, loose=True)
                                    lh = lb[3] - lb[1]
                                    if lh > 4.0 and (b[2] - b[0]) / lh > max(med_w[ch] * 1.30, med_w[ch] + 0.10):
                                        is_sus = True
                                        break
                        if not is_sus and wi + 1 < len(w_matches):
                            nw_str = w_matches[wi + 1].group(0)
                            if len(w_str) <= 3 and w_str.isalpha() and nw_str.isalpha() and len(nw_str) <= 5:
                                if nw_str.lower() not in _COMMON_SHORT_WORDS and w_str.lower() not in _COMMON_SHORT_WORDS:
                                    is_sus = True
                        if is_sus:
                            suspect_wis.append(wi)

                    if not suspect_wis:
                        continue
                    if len(suspect_wis) >= 3 or len(w_matches) <= 4:
                        crops.append(_ClearScanCrop(pi, line_idx, 0, len(stxt.split()), stxt, (x0, y0, x1, y1), False))
                    else:
                        # Merge 1-word-padded spans [wi-1, wi+2]
                        spans: list[list[int]] = []
                        n_tot_w = len(stxt.split())
                        for wi in suspect_wis:
                            ws0 = max(0, wi - 1)
                            we0 = min(n_tot_w, wi + 2)
                            if spans and ws0 <= spans[-1][1]:
                                spans[-1][1] = max(spans[-1][1], we0)
                            else:
                                spans.append([ws0, we0])
                        all_words = stxt.split()
                        for ws0, we0 in spans:
                            ci0 = word_char_ranges[min(ws0, len(word_char_ranges) - 1)][0]
                            ci1 = word_char_ranges[min(we0 - 1, len(word_char_ranges) - 1)][1] - 1
                            bx0 = tp.get_charbox(ci0, loose=True)
                            bx1 = tp.get_charbox(max(ci0, ci1), loose=True)
                            sx0 = min(bx0[0], bx1[0])
                            sy0 = min(y0, bx0[1], bx1[1])
                            sx1 = max(bx0[2], bx1[2])
                            sy1 = max(y1, bx0[3], bx1[3])
                            span_txt = " ".join(all_words[ws0:we0])
                            crops.append(_ClearScanCrop(pi, line_idx, ws0, we0, span_txt, (sx0, sy0, sx1, sy1), False))
            finally:
                tp = None
                pg = None

        # 3. Recognize uncached crops in 50-page chunks
        crop_keys = [
            hashlib.sha1(f"{c.page_idx}|{c.src_text}|{tuple(round(v, 1) for v in c.bbox)}".encode()).hexdigest()[:16]
            for c in crops
        ]
        miss_by_page: dict[int, list[int]] = defaultdict(list)
        for ci_idx, ck in enumerate(crop_keys):
            if ck not in cache:
                miss_by_page[crops[ci_idx].page_idx].append(ci_idx)

        if miss_by_page:
            miss_pages = sorted(miss_by_page)
            scale = 2.6
            surya_queue: list[tuple[int, Image.Image]] = []
            for chunk_start in range(0, len(miss_pages), 50):
                p_chunk = miss_pages[chunk_start : chunk_start + 50]
                batch_cis: list[int] = []
                batch_imgs: list[Image.Image] = []
                for pi in p_chunk:
                    w, h = page_dims[pi]
                    pg = None
                    try:
                        pg = pdf[pi]
                        arr = pg.render(scale=scale).to_numpy()[:, :, ::-1]
                    finally:
                        pg = None
                    hp, wp = arr.shape[:2]
                    for ci_idx in miss_by_page[pi]:
                        bx0, by0, bx1, by1 = crops[ci_idx].bbox
                        r0 = max(0, int((h - by1 - 2.4) * scale))
                        r1 = min(hp, int((h - by0 + 2.4) * scale))
                        c0 = max(0, int((bx0 - 3.0) * scale))
                        c1 = min(wp, int((bx1 + 3.0) * scale))
                        if r1 - r0 >= 5 and c1 - c0 >= 8:
                            batch_cis.append(ci_idx)
                            batch_imgs.append(Image.fromarray(arr[r0:r1, c0:c1]))
                        else:
                            cache[crop_keys[ci_idx]] = crops[ci_idx].src_text

                if batch_imgs:
                    onnx_out = _onnx_recognize(batch_imgs, batch_size=8)
                    for ci_idx, (txt, conf), _im in zip(batch_cis, onnx_out, batch_imgs):
                        cr = crops[ci_idx]
                        if cr.is_display and (not txt or conf < 0.62 or _has_foreign_letters(txt)):
                            w_p, h_p = page_dims[cr.page_idx]
                            bx0, by0, bx1, by1 = cr.bbox
                            sc_box = (
                                max(0.0, bx0 - 3.0),
                                max(0.0, by0 - 2.5),
                                max(0.0, w_p - (bx1 + 3.0)),
                                max(0.0, h_p - (by1 + 2.5)),
                            )
                            spg = None
                            try:
                                spg = pdf[cr.page_idx]
                                hi_im = spg.render(scale=4.5, crop=sc_box).to_pil().convert("RGB")
                            finally:
                                spg = None
                            surya_queue.append((ci_idx, hi_im))
                        else:
                            cache[crop_keys[ci_idx]] = txt
                print(
                    f"ClearScan repair: pages {min(chunk_start + 50, len(miss_pages))}/{len(miss_pages)} cached",
                    flush=True,
                )
                cpath.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

            if surya_queue:
                import torch
                from surya.foundation import FoundationPredictor
                from surya.recognition import RecognitionPredictor

                torch.set_num_threads(_effective_cpus())
                rec_pred = RecognitionPredictor(FoundationPredictor())
                for s in range(0, len(surya_queue), 16):
                    sub_q = surya_queue[s : s + 16]
                    preds = rec_pred(
                        [im for _, im in sub_q],
                        bboxes=[[[0, 0, im.width, im.height]] for _, im in sub_q],
                    )
                    for (ci_idx, _), pred in zip(sub_q, preds):
                        stxt_ocr = " ".join(ln.text for ln in pred.text_lines).strip()
                        if stxt_ocr and not _has_foreign_letters(_norm_ocr(stxt_ocr)):
                            cache[crop_keys[ci_idx]] = stxt_ocr
                        else:
                            cache[crop_keys[ci_idx]] = crops[ci_idx].src_text
                cpath.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    finally:
        gc.collect()
        pdf.close()

    # 4. Reconcile visual lines from cached crop OCR
    crops_by_line: dict[int, list[tuple[_ClearScanCrop, str]]] = defaultdict(list)
    for cr, ck in zip(crops, crop_keys):
        crops_by_line[cr.line_idx].append((cr, cache.get(ck, cr.src_text)))

    reconciled_lines: list[tuple[int, str, str, bool]] = []  # (pi, pdf_txt, rec_txt, is_disp)
    for li, (pi, stxt, sup_toks, is_disp) in enumerate(visual_lines):
        if li not in crops_by_line:
            reconciled_lines.append((pi, stxt, stxt, is_disp))
            continue
        entries = crops_by_line[li]
        words = stxt.split()
        if len(entries) == 1 and entries[0][0].w_start == 0 and entries[0][0].w_end >= len(words):
            rec_txt = reconcile_visual_line(stxt, entries[0][1], sup_toks)
            reconciled_lines.append((pi, stxt, rec_txt, is_disp))
        else:
            cur_words = list(words)
            # Apply right-to-left so word indices stay aligned
            for cr, ocr_s in sorted(entries, key=lambda x: -x[0].w_start):
                sub_pdf = " ".join(cur_words[cr.w_start : cr.w_end])
                sub_rec = reconcile_visual_line(sub_pdf, ocr_s, sup_toks)
                cur_words[cr.w_start : cr.w_end] = sub_rec.split()
            reconciled_lines.append((pi, stxt, " ".join(cur_words), is_disp))

    out, applied = _splice_reconciled_stream(markdown, reconciled_lines)
    unresolved = sorted({w for w in out.split() if "\ufffd" in w})
    return out, RepairReport(len(crops), applied, unresolved)


def _strip_md_callout(tok: str) -> tuple[str, str]:
    m = _MD_CALLOUT_TAIL_RE.search(tok)
    if m:
        return tok[: m.start()], m.group(1)
    return tok, ""


def _is_protected_md_token(tok: str) -> bool:
    return (
        not tok
        or tok.startswith(("!", "[", "(", "<", "{", "#", "|", "`", "http"))
        or "](" in tok
        or "{:" in tok
    )


def _splice_reconciled_stream(
    markdown: str,
    reconciled_lines: list[tuple[int, str, str, bool]],
) -> tuple[str, dict[str, str]]:
    fences: dict[str, str] = {}

    def _stash_fence(m: re.Match) -> str:
        key = f"\x00GRFENCE{len(fences)}\x00"
        fences[key] = m.group(0)
        return key

    masked = _FENCE_MASK_RE.sub(_stash_fence, markdown)

    # 1. Build display/heading line_map (including consecutive same-page display pairs like HOMER OS + İ YADA)
    line_map: dict[str, str] = {}
    for idx, (pi, pdf_ln, rec_ln, is_disp) in enumerate(reconciled_lines):
        if is_disp and rec_ln and not _has_foreign_letters(rec_ln):
            # Strip trailing TOC dot leaders when mapping TOC cells
            clean_pdf = re.sub(r"\s*[_.\-·]{3,}\s*\S*\s*$", "", pdf_ln).strip()
            clean_rec = re.sub(r"\s*[_.\-·]{3,}\s*\S*\s*$", "", rec_ln).strip()
            if clean_pdf and clean_rec:
                line_map[clean_pdf] = clean_rec
            line_map[pdf_ln.strip()] = rec_ln.strip()
            if idx + 1 < len(reconciled_lines):
                n_pi, n_pdf, n_rec, n_disp = reconciled_lines[idx + 1]
                if n_pi == pi and n_disp and len(pdf_ln) <= 30 and len(n_pdf) <= 30 and not _has_foreign_letters(n_rec):
                    line_map[f"{pdf_ln.strip()} {n_pdf.strip()}"] = f"{rec_ln.strip()} {n_rec.strip()}"

    out, applied = _replace_standalone_lines(masked, line_map)

    # 2. Build rejoined ground-truth token sequence from reconciled visual lines
    gt_tokens: list[str] = []
    carry_hyph = ""
    for _, _, rec_ln, _ in reconciled_lines:
        if not rec_ln:
            continue
        wlist = rec_ln.split()
        if not wlist:
            continue
        if carry_hyph:
            first_w = wlist[0]
            if first_w[:1].islower():
                wlist[0] = carry_hyph[:-1] + first_w
            else:
                gt_tokens.append(carry_hyph)
            carry_hyph = ""
        if len(wlist[-1]) >= 3 and wlist[-1].endswith("-") and any(c.isalpha() for c in wlist[-1]):
            carry_hyph = wlist.pop()
        gt_tokens.extend(wlist)
    if carry_hyph:
        gt_tokens.append(carry_hyph)

    # 3. Build unambiguous flanking-anchor maps:
    #    flank1[(prev_fold, next_fold)] -> Counter[rec_tok]
    #    flank2[(prev_fold, next_fold)] -> Counter[(rec_tok1, rec_tok2)]
    #    left2[(prev2_fold, prev1_fold)] -> Counter[rec_tok]
    #    right2[(next1_fold, next2_fold)] -> Counter[rec_tok]
    gt_tokens = [t for t in gt_tokens if any(c.isalnum() for c in t)]
    flank1: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    flank2: dict[tuple[str, str], Counter[tuple[str, str]]] = defaultdict(Counter)
    left2: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    right2: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)

    gt_folds = [_ascii_fold(_core(t)) for t in gt_tokens]
    n_gt = len(gt_tokens)
    for i in range(n_gt):
        w_cur = gt_tokens[i]
        if _has_foreign_letters(w_cur) or _bad(w_cur):
            continue
        if i > 0 and i + 1 < n_gt and gt_folds[i - 1] and gt_folds[i + 1]:
            flank1[(gt_folds[i - 1], gt_folds[i + 1])][w_cur] += 1
        if i > 0 and i + 2 < n_gt and gt_folds[i - 1] and gt_folds[i + 2]:
            w_nxt = gt_tokens[i + 1]
            if not _has_foreign_letters(w_nxt) and not _bad(w_nxt):
                flank2[(gt_folds[i - 1], gt_folds[i + 2])][(w_cur, w_nxt)] += 1
        if i >= 2 and gt_folds[i - 2] and gt_folds[i - 1]:
            left2[(gt_folds[i - 2], gt_folds[i - 1])][w_cur] += 1
        if i + 2 < n_gt and gt_folds[i + 1] and gt_folds[i + 2]:
            right2[(gt_folds[i + 1], gt_folds[i + 2])][w_cur] += 1

    # Also collect unambiguous direct (pdf_bad -> rec_good) votes for remaining _bad/\ufffd/suspect words
    direct_bad_votes: dict[str, Counter[str]] = defaultdict(Counter)
    for _, pdf_ln, rec_ln, _ in reconciled_lines:
        if pdf_ln == rec_ln:
            continue
        pw = [w for w in pdf_ln.split() if any(c.isalnum() for c in w)]
        rw = [w for w in rec_ln.split() if any(c.isalnum() for c in w)]
        if len(pw) == len(rw):
            for p_t, r_t in zip(pw, rw):
                p_c, r_c = _core(p_t), _core(r_t)
                if p_c != r_c and p_c and r_c and not _bad(r_c) and not _has_foreign_letters(r_c):
                    if _bad(p_c) or "\ufffd" in p_t:
                        direct_bad_votes[p_c][r_c] += 1
                    elif len(p_c) >= 5 and _phon_suspect(p_c) and not _phon_suspect(r_c):
                        direct_bad_votes[p_c][r_c] += 1
                        if "'" in p_c and "'" in r_c:
                            ps, p_suf = p_c.split("'", 1)
                            rs, r_suf = r_c.split("'", 1)
                            if ps != rs and p_suf == r_suf and len(ps) >= 5 and _phon_suspect(ps) and not _phon_suspect(rs):
                                direct_bad_votes[ps][rs] += 1

    def _accept_anchor_swap(md_phrase: str, rec_phrase: str) -> bool:
        if md_phrase == rec_phrase:
            return False
        mf = _ascii_fold(md_phrase)
        rf = _ascii_fold(rec_phrase)
        if not mf or not rf:
            return False
        if abs(len(rf) - len(mf)) > 6:
            return False
        # Do not drop Turkish diacritics on same-fold clean words
        if mf == rf and not _bad(md_phrase) and not any(c in rec_phrase for c in "ÂâÎîÛû"):
            if any(c in md_phrase for c in "şğüöçŞĞÜÖÇıİ"):
                return False
        sim = SequenceMatcher(None, mf, rf).ratio()
        return sim >= 0.56 or _is_subseq(mf, rf) or _is_subseq(rf, mf)

    def _transfer_punct_and_callout(orig_tok: str, rec_tok: str) -> str:
        base_tok, callout = _strip_md_callout(orig_tok)
        m_l = _LEAD_PUNCT_RE.match(base_tok)
        lead = m_l.group(1) if m_l else ""
        rest = base_tok[len(lead):]
        m_t = _TRAIL_PUNCT_RE.search(rest)
        trail = m_t.group(1) if m_t else ""
        _, rec_core, rec_trail = _split_punct_sup(rec_tok, frozenset())
        if not rec_core:
            return orig_tok
        use_trail = trail if trail else rec_trail
        return f"{lead}{rec_core}{use_trail}{callout}"

    # 4. Tokenize Markdown preserving exact whitespace and splice non-table/non-heading lines + headings
    parts = re.split(r"(\s+)", out)
    word_pos = [
        idx
        for idx in range(0, len(parts), 2)
        if parts[idx] and (any(c.isalnum() for c in parts[idx]) or _is_protected_md_token(parts[idx]))
    ]
    n_wp = len(word_pos)

    def _tok_fold(wp_i: int) -> str:
        t = parts[word_pos[wp_i]]
        if _is_protected_md_token(t):
            return ""
        base, _ = _strip_md_callout(t)
        return _ascii_fold(_core(base))

    def _same_para(wp_a: int, wp_b: int) -> bool:
        for idx in range(word_pos[wp_a] + 1, word_pos[wp_b], 2):
            if parts[idx].count("\n") >= 2:
                return False
        return True

    def _same_line(wp_a: int, wp_b: int) -> bool:
        for idx in range(word_pos[wp_a] + 1, word_pos[wp_b], 2):
            if "\n" in parts[idx]:
                return False
        return True

    w_i = 0
    while w_i < n_wp:
        cur_pidx = word_pos[w_i]
        cur_tok = parts[cur_pidx]
        if _is_protected_md_token(cur_tok):
            w_i += 1
            continue

        prev_f = _tok_fold(w_i - 1) if w_i > 0 and _same_para(w_i - 1, w_i) else ""

        # Try 2-to-1 merge on the same line (e.g. "ta dına" -> "tadına", "arına ya" -> "arınmaya")
        if prev_f and w_i + 2 < n_wp and _same_line(w_i, w_i + 1) and _same_para(w_i + 1, w_i + 2):
            next2_f = _tok_fold(w_i + 2)
            t2 = parts[word_pos[w_i + 1]]
            if next2_f and not _is_protected_md_token(t2):
                cand_ctr = flank1.get((prev_f, next2_f))
                if cand_ctr and len(cand_ctr) == 1:
                    rec_one = next(iter(cand_ctr))
                    b1, c1 = _strip_md_callout(cur_tok)
                    b2, c2 = _strip_md_callout(t2)
                    joined_fold = _ascii_fold(_core(b1) + _core(b2))
                    rec_fold = _ascii_fold(_core(rec_one))
                    if joined_fold and rec_fold and (
                        joined_fold == rec_fold
                        or (_is_subseq(joined_fold, rec_fold) and len(rec_fold) - len(joined_fold) <= 3)
                    ):
                        merged_tok = _transfer_punct_and_callout(b1 + b2 + c1 + c2, rec_one)
                        old_pair = f"{cur_tok} {t2}"
                        parts[cur_pidx] = merged_tok
                        parts[word_pos[w_i] + 1] = ""
                        parts[word_pos[w_i + 1]] = ""
                        applied[old_pair] = merged_tok
                        w_i += 2
                        continue

        # Try 2-to-2 flanked replacement (e.g. "Aklleus'un öfesini" -> "Akhilleus'un öfkesini", "birr sürürü" -> "bir sürü")
        if prev_f and w_i + 2 < n_wp and _same_para(w_i, w_i + 2):
            next2_f = _tok_fold(w_i + 2)
            t2 = parts[word_pos[w_i + 1]]
            if next2_f and not _is_protected_md_token(t2):
                cand2_ctr = flank2.get((prev_f, next2_f))
                if cand2_ctr and len(cand2_ctr) == 1:
                    r1, r2 = next(iter(cand2_ctr))
                    b1, _ = _strip_md_callout(cur_tok)
                    b2, _ = _strip_md_callout(t2)
                    if _accept_anchor_swap(b1, r1) or _accept_anchor_swap(b2, r2):
                        sim1 = SequenceMatcher(None, _ascii_fold(_core(b1)), _ascii_fold(_core(r1))).ratio()
                        sim2 = SequenceMatcher(None, _ascii_fold(_core(b2)), _ascii_fold(_core(r2))).ratio()
                        if sim1 >= 0.52 and sim2 >= 0.52:
                            nt1 = _transfer_punct_and_callout(cur_tok, r1) if _accept_anchor_swap(b1, r1) else cur_tok
                            nt2 = _transfer_punct_and_callout(t2, r2) if _accept_anchor_swap(b2, r2) else t2
                            if nt1 != cur_tok or nt2 != t2:
                                applied[f"{cur_tok} {t2}"] = f"{nt1} {nt2}"
                                parts[cur_pidx] = nt1
                                parts[word_pos[w_i + 1]] = nt2
                                w_i += 2
                                continue

        # Try 1-to-1 flanked replacement (prev_f, cur, next_f)
        next_f = _tok_fold(w_i + 1) if w_i + 1 < n_wp and _same_para(w_i, w_i + 1) else ""
        base_cur, _ = _strip_md_callout(cur_tok)
        if prev_f and next_f:
            cand_ctr = flank1.get((prev_f, next_f))
            if cand_ctr and len(cand_ctr) == 1:
                rec_one = next(iter(cand_ctr))
                if _accept_anchor_swap(base_cur, rec_one):
                    nt = _transfer_punct_and_callout(cur_tok, rec_one)
                    if nt != cur_tok:
                        applied[cur_tok] = nt
                        parts[cur_pidx] = nt
                        w_i += 1
                        continue

        # Sentence-edge fallback with 2 left or 2 right anchors
        if w_i >= 2 and _same_para(w_i - 2, w_i):
            p2_f, p1_f = _tok_fold(w_i - 2), _tok_fold(w_i - 1)
            if p2_f and p1_f:
                l_ctr = left2.get((p2_f, p1_f))
                if l_ctr and len(l_ctr) == 1:
                    rec_one = next(iter(l_ctr))
                    if _accept_anchor_swap(base_cur, rec_one):
                        nt = _transfer_punct_and_callout(cur_tok, rec_one)
                        if nt != cur_tok:
                            applied[cur_tok] = nt
                            parts[cur_pidx] = nt
                            w_i += 1
                            continue

        if w_i + 2 < n_wp and _same_para(w_i, w_i + 2):
            n1_f, n2_f = _tok_fold(w_i + 1), _tok_fold(w_i + 2)
            if n1_f and n2_f:
                r_ctr = right2.get((n1_f, n2_f))
                if r_ctr and len(r_ctr) == 1:
                    rec_one = next(iter(r_ctr))
                    if _accept_anchor_swap(base_cur, rec_one):
                        nt = _transfer_punct_and_callout(cur_tok, rec_one)
                        if nt != cur_tok:
                            applied[cur_tok] = nt
                            parts[cur_pidx] = nt
                            w_i += 1
                            continue

        # Direct unambiguous _bad/\ufffd/suspect fallback
        base_core = _core(base_cur)
        if base_core in direct_bad_votes:
            dv = direct_bad_votes[base_core]
            rec_one, cnt_v = dv.most_common(1)[0]
            tot_v = sum(dv.values())
            if (len(dv) == 1 and (_bad(base_core) or "\ufffd" in base_cur or cnt_v >= 2)) or (
                cnt_v >= 3 and cnt_v >= 0.85 * tot_v and _accept_anchor_swap(base_cur, rec_one)
            ):
                nt = _transfer_punct_and_callout(cur_tok, rec_one)
                if nt != cur_tok:
                    applied[cur_tok] = nt
                    parts[cur_pidx] = nt

        w_i += 1

    # Second right-to-left 1-to-1 pass so multi-word corrupt runs cascade from healed right neighbors
    word_pos2 = [
        idx
        for idx in range(0, len(parts), 2)
        if parts[idx] and (any(c.isalnum() for c in parts[idx]) or _is_protected_md_token(parts[idx]))
    ]
    parts, word_pos = parts, word_pos2
    n_wp = len(word_pos)
    for w_i in range(n_wp - 1, -1, -1):
        cur_pidx = word_pos[w_i]
        cur_tok = parts[cur_pidx]
        if _is_protected_md_token(cur_tok):
            continue
        base_cur, _ = _strip_md_callout(cur_tok)
        prev_f = _tok_fold(w_i - 1) if w_i > 0 and _same_para(w_i - 1, w_i) else ""
        next_f = _tok_fold(w_i + 1) if w_i + 1 < n_wp and _same_para(w_i, w_i + 1) else ""
        if prev_f and next_f:
            cand_ctr = flank1.get((prev_f, next_f))
            if cand_ctr and len(cand_ctr) == 1:
                rec_one = next(iter(cand_ctr))
                if _accept_anchor_swap(base_cur, rec_one):
                    nt = _transfer_punct_and_callout(cur_tok, rec_one)
                    if nt != cur_tok:
                        applied[cur_tok] = nt
                        parts[cur_pidx] = nt

    rebuilt = "".join(parts)
    for k, orig in fences.items():
        rebuilt = rebuilt.replace(k, orig)
    return rebuilt, applied


def repair_markdown(pdf_path: str | Path, markdown: str) -> tuple[str, RepairReport]:
    if _probe_clearscan_corruption(pdf_path):
        return _repair_clearscan_markdown(pdf_path, markdown)
    jobs = _scan_pdf(pdf_path)
    if not jobs:
        return markdown, RepairReport(0, {}, [])
    print(f"Glyph repair: recognizing {len(jobs)} line(s)", flush=True)
    ocrs = _recognize_jobs(pdf_path, jobs)
    out, applied, unresolved = _splice_markdown(markdown, jobs, ocrs)
    return out, RepairReport(len(jobs), applied, unresolved)
# @end PDF-MD-GLYPH
