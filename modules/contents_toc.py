from __future__ import annotations

from collections import Counter
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import NamedTuple

from modules.pdf_layout import BookLayoutProfile, extract_book_layout, fuzzy_layout_key

_FUZZY = str.maketrans(
    {
        "ı": "i", "İ": "i", "I": "i", "l": "i", "1": "i", "0": "o",
        "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g", "ü": "u", "Ü": "u",
        "ö": "o", "Ö": "o", "ç": "c", "Ç": "c", "â": "a", "î": "i", "û": "u",
    }
)
_SLUG = str.maketrans(
    {
        "ı": "i", "İ": "i", "I": "i",
        "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g", "ü": "u", "Ü": "u",
        "ö": "o", "Ö": "o", "ç": "c", "Ç": "c", "â": "a", "î": "i", "û": "u",
    }
)
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_PAGE_PAIR = re.compile(r"([^,]+?)\s*,\s*(\d{1,4})(?=\s|$)")
_TOC_PAIR_LINE = re.compile(r"^(?:[^,\n]{2,80}?,\s*\d{1,4}\s*)+$")
_TABLE_SEP = re.compile(r"^\|[\s|:-]+\|$")
_BOLUM = re.compile(r"^([IVXLCDMivxlcdm1l\d.]*)\s*(?:Bölüm|Kitap)\s*$", re.I)
_SUMMARY_BOLUM_RE = re.compile(r"^[IVXLCDMivxlcdm1l\d]+\.\s*(?:Bölüm|Kitap)\s*\(", re.I)
_BOOK_CHAP_RE = re.compile(
    r"^(?:[IVXLCDM\d]+\.\s*(?:Kitap|Bölüm|Kısım|Sahne)|Kitap\s+[IVXLCDM\d]+|Bölüm\s+[IVXLCDM\d]+)\b",
    re.I,
)
_IMPRINT_RE = re.compile(
    r"(?:\bISBN\b|Sertifika\s+No|\b\d+\.\s*BASIM\b|©|yayın\s+hakları|Tel[.:]\s*\(|www\.)",
    re.I,
)
_EXISTING_CH_RE = re.compile(r"\{:\s*#(ch-\d+)\s*\}")
_ROMAN_VALS = [("M", 1000), ("CM", 900), ("D", 500), ("CD", 400), ("C", 100), ("XC", 90),
               ("L", 50), ("XL", 40), ("X", 10), ("IX", 9), ("V", 5), ("IV", 4), ("I", 1)]
_VALID_ROMANS: dict[str, int] = {}


def _int_to_roman(n: int) -> str:
    out = []
    for sym, val in _ROMAN_VALS:
        while n >= val:
            out.append(sym)
            n -= val
    return "".join(out)


for _n in range(1, 60):
    _VALID_ROMANS[_int_to_roman(_n)] = _n

_GENERIC_PARTS = frozenset({"onsoz", "giris", "takdim", "ek", "ekler", "sonsoz", "kaynakca", "dizin", "notlar"})
_CONSONANTS = set("bcçdfgğhjklmnprsştvyzqxwBCÇDFGĞHJKLMNPRSŞTVYZQXW")
_TR_DIACRITICS = set("ÇĞİÖŞÜçğıöşüâîû")


class TocEntry(NamedTuple):
    title: str
    level: int
    anchor: str
    href: str = ""


class _TocItem(NamedTuple):
    lines: list[int]
    raw_title: str
    clean_title: str
    roman_hint: str
    page: str
    has_page: bool
    kind: str


class _BodyTarget(NamedTuple):
    anchor_line: int
    sub_line: int | None
    level: int
    roman_num: int | None
    title: str


def _tr_lower(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower()


def _slug(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[*_`·\\]+", "", text)
    return re.sub(r"[^a-z]", "", text.translate(_SLUG).lower())


def _key(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[*_`·\\]+", "", text)
    return re.sub(r"[^a-z]", "", text.translate(_FUZZY).lower())


def _words_key(text: str) -> list[str]:
    text = re.sub(r"<[^>]+>", " ", text)
    tokens = re.split(r"[\s\-–—/\\*_`·,.]+", text)
    return [k for tok in tokens if len(k := _key(tok)) >= 2]


def _clean_inline(text: str) -> str:
    text = re.sub(r"\[\^[^\]]+\]", "", text)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"<sup>\s*([A-Za-zÇĞİÖŞÜçğıöşü]+)\s*</sup>", r"\1", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[*_`·•\\]+", "", text)
    text = re.sub(r"(?<![A-Za-zÇĞİÖŞÜçğıöşü])[1iIlİı/]/(?=[A-Za-zÇĞİÖŞÜçğıöşü])", "il", text)
    text = re.sub(r"(?<=[A-Za-zÇĞİÖŞÜçğıöşü])/(?=[A-Za-zÇĞİÖŞÜçğıöşü])", "l", text)
    text = re.sub(r"\s*'\s*", "'", text)
    text = re.sub(r"\bİI(?=[a-zçğıöşü])", "İ", text)
    s = re.sub(r"\s+", " ", text).strip(" -–·•.")
    return re.sub(r"\bBölü$", "Bölüm", s)


def _is_toc_line(stripped: str) -> bool:
    return stripped.startswith("|") or bool(_TOC_PAIR_LINE.match(stripped))


# @start MD-EPUB-TOC
def _detach_toc_page(title: str, col_page: str) -> tuple[str, str, bool]:
    t = _clean_inline(title)
    col_clean = _clean_inline(col_page)
    p_col = re.sub(r"[^\d]", "", col_clean)
    p_rom = col_clean.strip(" _·.") if not p_col and re.fullmatch(r"[ivxlcığ1l]+", col_clean.strip(" _·."), re.I) else ""
    page = p_col or p_rom
    has_page = bool(page)

    if not page and (m := re.match(r"^(\d{1,4})\s+(.+)$", t)):
        page = m.group(1)
        t = m.group(2).strip()
        has_page = True
    if not page and (m := re.search(r"\s+(?:s\s*(\d{1,3})|(\d{1,4}))$", t)):
        page = f"5{m.group(1)}" if m.group(1) else m.group(2)
        t = t[: m.start()].strip(" -–·")
        has_page = True
    if not page and (m := re.search(r"\s+([ivxlcığ]{2,8})$", t)):
        if set(m.group(1).lower()) <= set("ivxlcığ"):
            page = m.group(1)
            t = t[: m.start()].strip(" -–·")
            has_page = True
    if not page and (m := re.search(r"(?<=[A-Za-zÇĞİÖŞÜçğıöşü])(\d{1,4})(?=\s|$)", t)):
        page = m.group(1)
        t = (t[: m.start()] + t[m.end() :]).strip()
        has_page = True
    if not page and (m := re.search(r"(?:-\s*|\s+)(\d{2,4})(?:\s+|$)", t)):
        page = m.group(1)
        t = (t[: m.start()] + ("- " if t[m.start()] == "-" else " ") + t[m.end() :]).strip()
        has_page = True
    return t.strip(" -–·"), page, has_page


def _parse_roman_prefix(text: str) -> tuple[str, str]:
    if m := re.match(r"^([IVXLCDMivxlcdm1l]{1,6})\.\s+(.+)$", text):
        raw = m.group(1)
        norm = raw.upper().replace("L", "I") if raw.islower() and set(raw) <= {"l", "v", "x", "i"} else raw.upper()
        norm = {
            "M": "III", "IVI": "IV", "XVD": "XVII", "XVM": "XVIII",
            "VLL": "VII", "VLLL": "VIII", "LL": "II",
        }.get(norm, norm)
        if norm in _VALID_ROMANS or set(raw.lower()) <= set("ivxlcdm1"):
            return (norm if norm in _VALID_ROMANS else raw.upper()), m.group(2).strip()
    return "", text


def _parse_bolum_roman(raw_prefix: str) -> int | None:
    tok = raw_prefix.strip().rstrip(".").upper()
    if not tok:
        return None
    if tok.isdigit():
        return int(tok)
    return _VALID_ROMANS.get(tok)


def _link(label: str, anchor: str) -> str:
    safe = label.replace("\\", "\\\\").replace("]", r"\]")
    return f"[{safe}](#{anchor})" if anchor else safe


def _prep_item(toc_item: _TocItem) -> tuple[str, list[str], int | None]:
    _, sub_toc = _parse_roman_prefix(toc_item.clean_title)
    txt = sub_toc if sub_toc else toc_item.clean_title
    return _key(txt), _words_key(txt), _VALID_ROMANS.get(toc_item.roman_hint)


def _prep_target(target: _BodyTarget) -> tuple[str, list[str]]:
    return _key(target.title), _words_key(target.title)


def _sim_fast(
    it_prep: tuple[str, list[str], int | None],
    full_prep: tuple[str, list[str]],
    tg_prep: tuple[str, list[str]],
    target: _BodyTarget,
) -> float:
    if it_prep[2] is not None and it_prep[0] in ("boium", "bolum", "kitap", ""):
        return (0.98 + (0.002 if target.level == 1 else 0.0)) if target.roman_num == it_prep[2] else 0.05
    kt, wt = (it_prep[0], it_prep[1]) if target.roman_num is not None and it_prep[0] else full_prep
    kh, wh = tg_prep
    if not kt or not kh:
        return 0.0
    seq_ratio = 0.0 if abs(len(kt) - len(kh)) > max(len(kt), len(kh)) * 0.68 else SequenceMatcher(None, kt, kh).ratio()
    bag_ratio = 0.0
    if wt and wh and abs(len(wt) - len(wh)) <= max(len(wt), len(wh)):
        matched_w = 0.0
        used: set[int] = set()
        for a in wt:
            best_j, best_s = -1, 0.0
            for j, b in enumerate(wh):
                if j not in used:
                    s = 1.0 if a == b else SequenceMatcher(None, a, b).ratio()
                    if s > best_s:
                        best_j, best_s = j, s
            if best_s >= 0.70 and best_j >= 0:
                used.add(best_j)
                matched_w += best_s
        bag_ratio = (2.0 * matched_w) / (len(wt) + len(wh))
    score = max(seq_ratio, 0.94 * bag_ratio)
    if it_prep[2] is not None and target.roman_num is not None and it_prep[2] == target.roman_num:
        score = min(1.0, score + 0.06)
    if target.level == 1:
        score += 0.002
    return score


def _sim(toc_item: _TocItem, target: _BodyTarget) -> float:
    return _sim_fast(
        _prep_item(toc_item),
        (_key(toc_item.clean_title), _words_key(toc_item.clean_title)),
        _prep_target(target),
        target,
    )


# @start MD-EPUB-TOC-RECON
def _word_cleanliness(w: str) -> float:
    score = 0.0
    letters = [c for c in w if c.isalpha()]
    if not letters:
        return -5.0
    if any(c.isdigit() for c in w):
        score -= 3.0
    if any(c in "/*\\_|" for c in w):
        score -= 3.0
    # Mixed-case OCR errors: trailing uppercase on lowercase word (`UğraklarL`) or stray lowercase inside ALL-CAPS (`TEPKi`)
    n_upper = sum(1 for c in letters if c.isupper())
    n_lower = len(letters) - n_upper
    if len(letters) >= 3 and w[-1].isupper() and n_lower >= 2:
        score -= 2.5
    if len(letters) >= 3 and n_upper >= 2 and 0 < n_lower <= 2 and not (w[0].isupper() and all(c.islower() for c in letters[1:])):
        score -= 2.2
    if w[0] == "I" and len(w) > 2 and all(c.islower() for c in letters[1:]) and _tr_lower(w).startswith("ınsan"):
        score -= 1.0
    consec_c = 0
    low = _tr_lower(w)
    for ch in letters:
        consec_c = consec_c + 1 if ch in _CONSONANTS else 0
        if consec_c >= 3 and not any(k in low for k in ("skh", "khr", "str", "ntr", "mph", "lkh", "rkh", "sthm", "mps", "türk")):
            score -= 1.5
    if low.endswith(("'run", "'nm")):
        score -= 2.0
    if low.endswith(("'nın", "'nin", "'nun", "'nün")):
        score += 0.8
    if "'" in w:
        score += 0.3
    if w[0].isupper():
        score += 0.15
    score += 0.08 * sum(1 for c in letters if c in _TR_DIACRITICS)
    score += 0.04 * len(letters)
    return score


def _merge_word_pair(wt: str, wb: str, prefer_toc: bool = True) -> str:
    if wt == wb:
        return wt
    if _tr_lower(wt) == _tr_lower(wb):
        st, sb = _word_cleanliness(wt), _word_cleanliness(wb)
        if abs(st - sb) > 0.05:
            return wt if st > sb else wb
        return wt if wt[0].isupper() and not wb[0].isupper() else wb
    for a, b in ((wt, wb), (wb, wt)):
        if "'" in a and "'" not in b:
            stem, _suf = a.split("'", 1)
            if _tr_lower(b).startswith(_tr_lower(stem)) and len(b) > len(stem):
                cand = f"{stem}'{b[len(stem):]}"
                if _word_cleanliness(cand) >= max(_word_cleanliness(wt), _word_cleanliness(wb)):
                    return cand
    if wt[0] == "İ" and wb[0] == "I" and len(wb) >= len(wt):
        cand = "İ" + wb[1:]
        if _word_cleanliness(cand) >= max(_word_cleanliness(wt), _word_cleanliness(wb)):
            return cand
    if wb[0] == "İ" and wt[0] == "I" and len(wt) >= len(wb):
        cand = "İ" + wt[1:]
        if _word_cleanliness(cand) >= max(_word_cleanliness(wt), _word_cleanliness(wb)):
            return cand
    st, sb = _word_cleanliness(wt), _word_cleanliness(wb)
    if abs(st - sb) <= 0.12:
        return wt if prefer_toc else wb
    return wt if st > sb else wb


def _collapse_ocr_splits(tokens: list[str], ref_tokens: list[str]) -> list[str]:
    ref_keys = {_key(r): r for r in ref_tokens if len(_key(r)) >= 3}
    out: list[str] = []
    i = 0
    while i < len(tokens):
        merged = None
        for span in (3, 2):
            if i + span <= len(tokens):
                joined = "".join(tokens[i : i + span])
                if _key(joined) in ref_keys:
                    merged = ref_keys[_key(joined)]
                    i += span
                    break
        if merged is not None:
            out.append(merged)
        else:
            out.append(tokens[i])
            i += 1
    return out


def _dash_positions(s: str) -> set[str]:
    """Record `_key` of words immediately followed by an explicit ` - ` or ` – ` dash separator."""
    after_keys: set[str] = set()
    for m in re.finditer(r"(\S+)\s+[–—-]\s+", s):
        if k := _key(m.group(1)):
            after_keys.add(k)
    return after_keys


def _reconcile_titles(toc_item: _TocItem, target: _BodyTarget) -> tuple[str, str | None, str]:
    """Return (canonical_toc_title, canonical_bolum_heading_or_None, canonical_main_heading)."""
    _, toc_sub = _parse_roman_prefix(toc_item.clean_title)
    t_str = _clean_inline(toc_sub if target.roman_num is not None and toc_sub else toc_item.clean_title)
    b_str = _clean_inline(target.title)
    if target.roman_num is not None:
        t_str = re.sub(r"\b[IVXLCDM]{1,6}\.\s+", "", t_str).strip(" -–")
        b_str = re.sub(r"^[IVXLCDM\d]{1,6}\.\s+", "", b_str).strip(" -–")

    dashes = _dash_positions(b_str) | (_dash_positions(t_str) if " – " in t_str or " - " in t_str else set())
    t_words = [w for w in re.split(r"[\s\-–—]+", t_str) if w]
    b_words = [w for w in re.split(r"[\s\-–—]+", b_str) if w]
    t_words = _collapse_ocr_splits(t_words, b_words)
    b_words = _collapse_ocr_splits(b_words, t_words)

    seq_r = SequenceMatcher(None, _key(" ".join(t_words)), _key(" ".join(b_words))).ratio()
    if seq_r < 0.72 and len(b_words) >= 2:
        t_reordered: list[str] = []
        used: set[int] = set()
        for bw in b_words:
            best_i, best_s = -1, 0.0
            for idx, tw in enumerate(t_words):
                if idx not in used:
                    s = SequenceMatcher(None, _key(tw), _key(bw)).ratio()
                    if s > best_s:
                        best_i, best_s = idx, s
            if best_s >= 0.70 and best_i >= 0:
                used.add(best_i)
                t_reordered.append(t_words[best_i])
            else:
                t_reordered.append(bw)
        if len(used) >= max(1, len(b_words) - 1):
            t_words = t_reordered

    t_keys = [_key(w) for w in t_words]
    b_keys = [_key(w) for w in b_words]
    prefer_toc = sum(_word_cleanliness(w) for w in t_words) >= sum(_word_cleanliness(w) for w in b_words)
    sm = SequenceMatcher(None, t_keys, b_keys)
    canon_words: list[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for tw, bw in zip(t_words[i1:i2], b_words[j1:j2]):
                canon_words.append(_merge_word_pair(tw, bw, prefer_toc))
        elif tag == "replace" and (i2 - i1) == (j2 - j1):
            for tw, bw in zip(t_words[i1:i2], b_words[j1:j2]):
                if SequenceMatcher(None, _key(tw), _key(bw)).ratio() >= 0.60:
                    canon_words.append(_merge_word_pair(tw, bw, prefer_toc))
                else:
                    canon_words.append(bw if _word_cleanliness(bw) >= _word_cleanliness(tw) else tw)
        else:
            seg_t, seg_b = t_words[i1:i2], b_words[j1:j2]
            score_t = sum(_word_cleanliness(w) for w in seg_t) / max(1, len(seg_t))
            score_b = sum(_word_cleanliness(w) for w in seg_b) / max(1, len(seg_b))
            canon_words.extend(seg_b if (seg_b and score_b >= score_t) else seg_t)

    if canon_words:
        pieces = []
        for idx, w in enumerate(canon_words):
            pieces.append(w)
            if idx + 1 < len(canon_words) and _key(w) in dashes:
                pieces.append("–")
        clean_sub = " ".join(pieces)
    else:
        clean_sub = b_str or t_str

    if target.roman_num is not None:
        rom = _int_to_roman(target.roman_num)
        if target.sub_line is None and clean_sub.lower() in ("bölüm", "kitap", "kısım", "sahne"):
            full_lbl = f"{rom}. {clean_sub}"
            return full_lbl, None, full_lbl
        return f"{rom}. {clean_sub}", f"{rom}. Bölüm", clean_sub
    return clean_sub, None, clean_sub
# @end MD-EPUB-TOC-RECON


def _heal_toc_romans(items: list[_TocItem]) -> list[_TocItem]:
    out = list(items)
    n = len(out)
    i = 0
    while i < n:
        if not _BOLUM.match(out[i].clean_title):
            i += 1
            continue
        j = i + 1
        while j < n and _BOLUM.match(out[j].clean_title):
            j += 1
        run_len = j - i
        if run_len >= 3:
            nums = [_VALID_ROMANS.get(out[k].roman_hint) for k in range(i, j)]
            offsets = Counter(val - pos for pos, val in enumerate(nums) if val is not None)
            if offsets:
                best_off, best_cnt = offsets.most_common(1)[0]
                if best_cnt >= max(2, run_len // 2):
                    for pos in range(run_len):
                        exp_val = pos + best_off
                        if 1 <= exp_val <= 59 and nums[pos] != exp_val:
                            rom = _int_to_roman(exp_val)
                            unit = "Kitap" if "kitap" in out[i + pos].clean_title.lower() else "Bölüm"
                            out[i + pos] = out[i + pos]._replace(
                                clean_title=f"{rom}. {unit}",
                                roman_hint=rom,
                            )
        i = j
    return out


def _is_part_item(
    clean_title: str,
    has_page: bool,
    roman_hint: str,
    next_has_roman: bool,
    layout: BookLayoutProfile | None = None,
    target_has_roman: bool = False,
) -> bool:
    if roman_hint or target_has_roman or _BOLUM.match(clean_title):
        return False
    sl = _slug(clean_title)
    if sl in _GENERIC_PARTS:
        return True
    if not clean_title.isupper():
        return False
    if next_has_roman:
        return True
    if layout is not None and fuzzy_layout_key(clean_title) in layout.part_divider_keys:
        return True
    return not has_page


def _collect_body_targets(
    lines: list[str], end: int, layout: BookLayoutProfile | None = None
) -> list[_BodyTarget]:
    raw_headings: list[tuple[int, int, str]] = []
    for n in range(end, len(lines)):
        if m := _HEADING.match(lines[n]):
            lvl = len(m.group(1))
            txt = m.group(2).strip()
            if len(_slug(txt)) <= 1:
                continue
            raw_headings.append((n, lvl, txt))

    if layout is not None:
        rkeys = set(layout.running_header_keys)
    else:
        rkeys = _cluster_running_keys(
            [
                fuzzy_layout_key(_clean_inline(txt))
                for _, _, txt in raw_headings
                if not _BOOK_CHAP_RE.match(_clean_inline(txt)) and not re.match(r"^\d+\.", _clean_inline(txt))
            ]
        )
    opening_keys = {op.fuzzy_key for op in layout.chapter_openings} if layout is not None else set()
    main_dividers = (
        set(layout.part_divider_keys) - {"onsoz", "onsuz", "giris", "sunus", "takdim", "ekler", "dizin", "notlar", "kaynakca"}
        if layout is not None
        else set()
    )
    work_div_line = next(
        (n for n, lvl, txt in raw_headings if lvl <= 2 and fuzzy_layout_key(_clean_inline(txt)) in main_dividers),
        -1,
    )
    post_div_bolums = (
        sum(1 for n, lvl, txt in raw_headings if n > work_div_line and lvl <= 2 and _BOLUM.match(_clean_inline(txt)))
        if work_div_line >= 0
        else 0
    )
    has_h1_bolum = any(
        lvl == 1 and _BOLUM.match(_clean_inline(txt)) and (work_div_line < 0 or post_div_bolums < 3 or n > work_div_line)
        for n, lvl, txt in raw_headings
    )

    targets: list[_BodyTarget] = []
    seen_major_slugs: set[str] = set()
    seen_romans: set[int] = set()
    idx = 0
    while idx < len(raw_headings):
        n, lvl, txt = raw_headings[idx]
        clean_txt = _clean_inline(txt)
        fk = fuzzy_layout_key(clean_txt)
        if lvl >= 3 and rkeys and _matches_running_key(fk, rkeys):
            idx += 1
            continue
        if _SUMMARY_BOLUM_RE.match(clean_txt):
            idx += 1
            continue
        bm = _BOLUM.match(clean_txt)
        if bm:
            rnum = _parse_bolum_roman(bm.group(1))
            if work_div_line >= 0 and post_div_bolums >= 3 and n < work_div_line:
                idx += 1
                continue
            if (has_h1_bolum and lvl >= 2) or (lvl >= 3 and (rnum in seen_romans or (opening_keys and fk not in opening_keys))):
                idx += 1
                continue
            if idx + 1 < len(raw_headings):
                n2, lvl2, txt2 = raw_headings[idx + 1]
                between = [lines[k].strip() for k in range(n + 1, n2) if lines[k].strip()]
                if not between and not _BOLUM.match(_clean_inline(txt2)) and lvl2 <= 3:
                    if rnum is not None:
                        seen_romans.add(rnum)
                    targets.append(_BodyTarget(n, n2, 1, rnum, _clean_inline(txt2)))
                    idx += 2
                    continue
            unit = "Kitap" if "kitap" in clean_txt.lower() else "Bölüm"
            canon_b = f"{_int_to_roman(rnum)}. {unit}" if rnum else clean_txt
            if rnum is not None:
                seen_romans.add(rnum)
            targets.append(_BodyTarget(n, None, lvl, rnum, canon_b))
            idx += 1
            continue
        sl = _key(clean_txt)
        if lvl >= 3 and any(s == sl or SequenceMatcher(None, sl, s).ratio() >= 0.85 for s in seen_major_slugs):
            idx += 1
            continue
        if lvl == 2 and len(sl) >= 12 and any(SequenceMatcher(None, sl, s).ratio() >= 0.85 for s in seen_major_slugs):
            idx += 1
            continue
        if lvl <= 2 and sl:
            seen_major_slugs.add(sl)
        targets.append(_BodyTarget(n, None, lvl, None, clean_txt))
        idx += 1

    bolum_idxs = [k for k, t in enumerate(targets) if t.roman_num is not None or t.sub_line is not None]
    for pos, k in enumerate(bolum_idxs):
        prev_num = targets[bolum_idxs[pos - 1]].roman_num if pos > 0 else 0
        next_num = targets[bolum_idxs[pos + 1]].roman_num if pos + 1 < len(bolum_idxs) else None
        cur = targets[k].roman_num
        if prev_num and next_num and next_num - prev_num == 2 and cur != prev_num + 1:
            fixed_num = prev_num + 1
            new_t = f"{_int_to_roman(fixed_num)}. Bölüm" if targets[k].sub_line is None else targets[k].title
            targets[k] = targets[k]._replace(roman_num=fixed_num, title=new_t)
        elif cur is None and prev_num:
            fixed_num = prev_num + 1
            new_t = f"{_int_to_roman(fixed_num)}. Bölüm" if targets[k].sub_line is None else targets[k].title
            targets[k] = targets[k]._replace(roman_num=fixed_num, title=new_t)
    return targets


# @start MD-EPUB-TOC-DP
def _align_monotonic_dp(items: list[_TocItem], targets: list[_BodyTarget], min_score: float = 0.50) -> list[int | None]:
    n, m = len(items), len(targets)
    if not n or not m:
        return [None] * n
    it_preps = [_prep_item(it) for it in items]
    full_preps = [(_key(it.clean_title), _words_key(it.clean_title)) for it in items]
    tg_preps = [_prep_target(tg) for tg in targets]
    scores = [
        [_sim_fast(it_preps[i], full_preps[i], tg_preps[j], targets[j]) - 1e-5 * j for j in range(m)]
        for i in range(n)
    ]
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    choice = [[0] * (m + 1) for _ in range(n + 1)]

    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            best = dp[i][j + 1]
            act = 0
            if dp[i + 1][j] > best:
                best = dp[i + 1][j]
                act = 1
            s = scores[i][j]
            if s >= min_score:
                cand = (s - 0.25) + dp[i + 1][j + 1]
                if cand > best:
                    best = cand
                    act = 2
            dp[i][j] = best
            choice[i][j] = act

    matched: list[int | None] = [None] * n
    i, j = 0, 0
    while i < n and j < m:
        act = choice[i][j]
        if act == 2:
            matched[i] = j
            i += 1
            j += 1
        elif act == 1:
            i += 1
        else:
            j += 1
    return matched
# @end MD-EPUB-TOC-DP


def _matches_running_key(sk: str, rkeys: set[str]) -> bool:
    if not sk:
        return False
    for rk in rkeys:
        if sk == rk or SequenceMatcher(None, sk, rk).ratio() >= 0.76:
            return True
        if len(sk) >= 7 and len(rk) >= 7 and sk[:3] == rk[:3] and sk[-3:] == rk[-3:]:
            if SequenceMatcher(None, sk, rk).ratio() >= 0.68:
                return True
    return False


def _cluster_running_keys(keys: list[str], pdf_path: Path | str | None = None) -> set[str]:
    counts = Counter(k for k in keys if len(k) >= 4)
    clusters: list[list[str]] = []
    for k, _ in counts.most_common():
        placed = False
        for cl in clusters:
            if _matches_running_key(k, {cl[0]}):
                cl.append(k)
                placed = True
                break
        if not placed:
            clusters.append([k])
    rkeys = {cl[0] for cl in clusters if sum(counts[x] for x in cl) >= 3}

    layout = extract_book_layout(pdf_path)
    if layout is not None:
        rkeys |= {_key(rk) for rk in layout.running_header_keys if len(_key(rk)) >= 4}
    return rkeys


def _synthesize_tocless_chapters(
    lines: list[str], markdown: str, pdf_path: Path | str | None = None
) -> tuple[str, list[TocEntry]]:
    existing: list[TocEntry] = []
    for ln in lines:
        if (hm := _HEADING.match(ln)) and (am := _EXISTING_CH_RE.search(hm.group(2))):
            ct = _clean_inline(_EXISTING_CH_RE.sub("", hm.group(2)))
            existing.append(TocEntry(ct, 1, am.group(1)))
    if existing:
        return markdown, existing

    all_heads: list[tuple[int, int, str, str]] = []
    for i, ln in enumerate(lines):
        if m := _HEADING.match(ln):
            ct = _clean_inline(m.group(2))
            if len(_slug(ct)) >= 2:
                all_heads.append((i, len(m.group(1)), ct, _key(ct)))

    rkeys = _cluster_running_keys(
        [k for _, _, ct, k in all_heads if not _BOOK_CHAP_RE.match(ct) and not re.match(r"^\d+\.", ct)],
        pdf_path,
    )
    imprint_limit = min(len(lines), max(25, len(lines) // 4))
    imprint_end = max((i for i in range(imprint_limit) if _IMPRINT_RE.search(lines[i])), default=-1)
    if imprint_end >= 0:
        pre_keys = {k for i, _, ct, k in all_heads if i < imprint_end and len(ct.split()) <= 4 and len(k) >= 4}
        post_keys = {k for i, _, ct, k in all_heads if imprint_end < i <= imprint_end + 15 and len(ct.split()) <= 4}
        rkeys |= (pre_keys & post_keys)

    if imprint_end < 0:
        body_start = 0
    else:
        body_start = next(
            (
                i
                for i, lvl, ct, k in all_heads
                if i > imprint_end and lvl == 1 and (_BOOK_CHAP_RE.match(ct) or not _matches_running_key(k, rkeys))
            ),
            -1,
        )
        if body_start < 0:
            return markdown, []

    first_book_chap = next((i for i, _, ct, _ in all_heads if i >= body_start and _BOOK_CHAP_RE.match(ct)), None)

    def _precedes_book_chap(idx: int) -> bool:
        for j in range(idx + 1, len(lines)):
            s = lines[j].strip()
            if not s or s.startswith("![") or re.fullmatch(r"[-*_\\\s]{3,}", s):
                continue
            return bool((hm := _HEADING.match(lines[j])) and _BOOK_CHAP_RE.match(_clean_inline(hm.group(2))))
        return False

    def _after_terminal_prose(idx: int) -> bool:
        for j in range(idx - 1, body_start - 1, -1):
            s = lines[j].strip()
            if not s or s.startswith("![") or re.fullmatch(r"[-*_\\\s]{3,}", s):
                continue
            return bool(not _HEADING.match(lines[j]) and re.search(r"[.!?:…\"”'’)\]]\s*$", s))
        return False

    chapter_cands: list[tuple[int, str]] = []
    demote_h2: dict[int, str] = {}
    to_drop: set[int] = set()
    kept_intro_sub = False
    seen_tocless_keys: set[str] = set()

    for i, lvl, ct, k in all_heads:
        if i < body_start:
            continue
        if _BOOK_CHAP_RE.match(ct):
            if _SUMMARY_BOLUM_RE.match(ct):
                continue
            if lvl >= 3 or (lvl >= 2 and k in seen_tocless_keys):
                to_drop.add(i)
                continue
            seen_tocless_keys.add(k)
            chapter_cands.append((i, ct))
        elif _matches_running_key(k, rkeys):
            if _precedes_book_chap(i):
                to_drop.add(i)
            elif first_book_chap is not None and i < first_book_chap and _after_terminal_prose(i) and not kept_intro_sub:
                demote_h2[i] = ct
                kept_intro_sub = True
            else:
                to_drop.add(i)
        elif lvl == 1:
            chapter_cands.append((i, ct))

    if len(chapter_cands) < 2:
        return markdown, []

    out_lines = list(lines)
    for idx, ct in demote_h2.items():
        fn_h = "".join(re.findall(r"\[\^[^\]]+\]", out_lines[idx]))
        out_lines[idx] = f"## {ct}{fn_h}"

    entries: list[TocEntry] = []
    for seq, (idx, ct) in enumerate(chapter_cands, 1):
        anchor = f"ch-{seq:03d}"
        fn_h = "".join(re.findall(r"\[\^[^\]]+\]", out_lines[idx]))
        out_lines[idx] = f"# {ct}{fn_h} {{: #{anchor}}}"
        entries.append(TocEntry(ct, 1, anchor))

    kept = [ln for idx, ln in enumerate(out_lines) if idx not in to_drop]
    return "\n".join(kept) + ("\n" if markdown.endswith("\n") else ""), entries


def link_contents(markdown: str, pdf_path: Path | str | None = None) -> tuple[str, list[TocEntry]]:
    """Link İçindekiler entries to body chapters via DP, or synthesize chapter anchors for TOC-less books."""
    fences: dict[str, str] = {}

    def _mask_fence(m: re.Match) -> str:
        key = f"\x00TOCFENCE{len(fences)}\x00"
        fences[key] = m.group(0)
        return key

    def _restore(text: str) -> str:
        for k, v in fences.items():
            text = text.replace(k, v)
        return text

    masked_md = re.sub(r"(?m)^(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^\1[ \t]*$|\Z)", _mask_fence, markdown)
    lines = masked_md.splitlines()
    anchor_strip = re.compile(r"\{:\s*#[A-Za-z0-9_:-]+\s*\}")
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if (m := _HEADING.match(line)) and _slug(anchor_strip.sub("", m.group(2))) == "icindekiler"
        ),
        None,
    )
    if start is None:
        out_md, ents = _synthesize_tocless_chapters(lines, masked_md, pdf_path)
        return _restore(out_md), ents

    layout = extract_book_layout(pdf_path)
    if "{:" in lines[start]:
        link_re = re.compile(r"^\[((?:\\.|[^\]])+)\]\(#(ch-\d+)\)$")
        parsed_rows: list[tuple[str, str, str]] = []
        for j in range(start + 1, len(lines)):
            st = lines[j].strip()
            if (hm := _HEADING.match(lines[j])) and not _TOC_PAIR_LINE.match(hm.group(2).strip()):
                break
            if st.startswith("|") and not _TABLE_SEP.match(st):
                cells = [c.strip() for c in st.strip("|").split("|")]
                c0 = cells[0] if cells else ""
                c1 = cells[1] if len(cells) > 1 else ""
                if lm := link_re.match(c0):
                    parsed_rows.append((lm.group(1).replace(r"\]", "]").replace("\\\\", "\\"), c1, lm.group(2)))
                elif _clean_inline(c0):
                    parsed_rows.append((_clean_inline(c0), c1, ""))
            elif st.startswith("- ["):
                if lm := re.match(r"^-\s+\[((?:\\.|[^\]])+)\]\(#(ch-\d+)\)(?:,\s*(.*))?$", st):
                    parsed_rows.append((lm.group(1).replace(r"\]", "]").replace("\\\\", "\\"), (lm.group(3) or "").strip(), lm.group(2)))
            elif st.startswith("- "):
                raw_li = st[2:].strip()
                ct_li, pg_li, _ = _detach_toc_page(raw_li, "")
                if ct_li:
                    parsed_rows.append((ct_li, pg_li, ""))
            elif st.startswith("**") and st.endswith("**"):
                inner = st[2:-2].strip()
                if lm := link_re.match(inner):
                    parsed_rows.append((lm.group(1).replace(r"\]", "]").replace("\\\\", "\\"), "", lm.group(2)))
                elif _clean_inline(inner):
                    parsed_rows.append((_clean_inline(inner), "", ""))
        if any(a for _, _, a in parsed_rows):
            row_flags = [
                _is_part_item(
                    lbl,
                    bool(pg),
                    _parse_roman_prefix(lbl)[0],
                    bool(idx_r + 1 < len(parsed_rows) and _parse_roman_prefix(parsed_rows[idx_r + 1][0])[0]),
                    layout,
                )
                for idx_r, (lbl, pg, _) in enumerate(parsed_rows)
            ]
            has_parts = any(row_flags)
            seen_part = False
            idem_entries: list[TocEntry] = []
            for (lbl, _pg, anc), is_part in zip(parsed_rows, row_flags):
                if is_part:
                    lvl = 1
                    seen_part = True
                else:
                    lvl = 2 if (has_parts and seen_part) else 1
                idem_entries.append(TocEntry(lbl, lvl, anc))
            return markdown, idem_entries

    raw_items: list[_TocItem] = []
    toc_image_lines: list[int] = []
    end = len(lines)
    i = start + 1
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("!["):
            toc_image_lines.append(i)
            i += 1
            continue
        heading = _HEADING.match(line)
        if heading:
            title = heading.group(2)
            if not _TOC_PAIR_LINE.match(title.strip()):
                first_content = ""
                for j in range(i + 1, len(lines)):
                    cand = lines[j].strip()
                    if not cand or cand.startswith("![") or re.fullmatch(r"[-*_]{3,}", cand):
                        continue
                    if _HEADING.match(lines[j]):
                        continue
                    first_content = cand
                    break
                if first_content and not _is_toc_line(first_content):
                    end = i
                    break
            pairs = _PAGE_PAIR.findall(title) if _TOC_PAIR_LINE.match(title.strip()) else []
            if pairs:
                for t, p in pairs:
                    ct, page, hp = _detach_toc_page(t, p)
                    rom, _ = _parse_roman_prefix(ct)
                    raw_items.append(_TocItem([i], t.strip(), ct, rom, page, hp, "pair"))
            else:
                ct, page, hp = _detach_toc_page(title, "")
                rom, _ = _parse_roman_prefix(ct)
                raw_items.append(_TocItem([i], title, ct, rom, page, hp, "heading"))
        elif stripped.startswith("|") and not _TABLE_SEP.match(stripped):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if cells and _clean_inline(cells[0]) and not set(cells[0]) <= {"-", ":", " "}:
                ct, page, hp = _detach_toc_page(cells[0], cells[1] if len(cells) > 1 else "")
                if ct:
                    rom, _ = _parse_roman_prefix(ct)
                    raw_items.append(_TocItem([i], cells[0], ct, rom, page, hp, "table"))
        elif _TOC_PAIR_LINE.match(stripped) and not stripped.startswith("!"):
            for t, p in _PAGE_PAIR.findall(stripped):
                ct, page, hp = _detach_toc_page(t, p)
                rom, _ = _parse_roman_prefix(ct)
                raw_items.append(_TocItem([i], t.strip(), ct, rom, page, hp, "pair"))
        i += 1

    for img_ln in toc_image_lines:
        if img_ln < end:
            lines[img_ln] = ""

    targets = _collect_body_targets(lines, end, layout)

    items: list[_TocItem] = []
    k = 0
    while k < len(raw_items):
        cur = raw_items[k]
        while (
            cur.kind == "table"
            and not cur.has_page
            and not _BOLUM.match(cur.clean_title)
            and _slug(cur.clean_title) not in _GENERIC_PARTS
            and not (layout is not None and cur.clean_title.isupper() and fuzzy_layout_key(cur.clean_title) in layout.part_divider_keys)
            and k + 1 < len(raw_items)
            and raw_items[k + 1].kind == "table"
            and not raw_items[k + 1].roman_hint
            and not _BOLUM.match(raw_items[k + 1].clean_title)
            and not (raw_items[k + 1].clean_title.isupper() and not cur.clean_title.isupper())
        ):
            nxt = raw_items[k + 1]
            sep = " - " if nxt.raw_title.lstrip().startswith(("-", "–")) else " "
            joined_ct = f"{cur.clean_title}{sep}{nxt.clean_title}".strip()
            joined_item = _TocItem(
                cur.lines + nxt.lines,
                f"{cur.raw_title} {nxt.raw_title}",
                joined_ct,
                cur.roman_hint,
                nxt.page,
                nxt.has_page,
                "table",
            )
            s_cur = max((_sim(cur, t) for t in targets), default=0.0)
            s_nxt = max((_sim(nxt, t) for t in targets), default=0.0)
            s_join = max((_sim(joined_item, t) for t in targets), default=0.0)
            starts_cont = bool(nxt.clean_title) and (nxt.clean_title[0].islower() or nxt.raw_title.lstrip().startswith(("-", "–")))
            if starts_cont or s_join > max(s_cur, s_nxt) + 0.05:
                cur = joined_item
                k += 1
                if cur.has_page:
                    break
            else:
                break
        items.append(cur)
        k += 1

    items = _heal_toc_romans(items)
    matched = _align_monotonic_dp(items, targets)

    part_flags = [
        _is_part_item(
            it.clean_title,
            it.has_page,
            it.roman_hint,
            bool(idx_it + 1 < len(items) and items[idx_it + 1].roman_hint),
            layout,
            target_has_roman=bool(t_i is not None and targets[t_i].roman_num is not None),
        )
        for idx_it, (it, t_i) in enumerate(zip(items, matched))
    ]
    has_parts = any(part_flags)
    seen_part = False
    entries: list[TocEntry] = []
    by_line: dict[int, list[tuple[str, str, str]]] = {}
    lines_to_drop: set[int] = set()
    seq = 0

    for item, t_idx, is_part in zip(items, matched, part_flags):
        if is_part:
            level = 1
            seen_part = True
        else:
            level = 2 if (has_parts and seen_part) else 1

        anchor = ""
        canon_toc = item.clean_title
        if t_idx is not None:
            target = targets[t_idx]
            canon_toc, canon_bolum, canon_main = _reconcile_titles(item, target)
            seq += 1
            anchor = f"ch-{seq:03d}"
            if target.sub_line is not None and canon_bolum is not None:
                m1 = _HEADING.match(lines[target.anchor_line])
                h1_marks = "#" if m1 and len(m1.group(1)) <= 2 else (m1.group(1) if m1 else "#")
                fn1 = "".join(re.findall(r"\[\^[^\]]+\]", lines[target.anchor_line]))
                lines[target.anchor_line] = f"{h1_marks} {canon_bolum}{fn1} {{: #{anchor}}}"
                m2 = _HEADING.match(lines[target.sub_line])
                h2_marks = m2.group(1) if m2 else "##"
                fn2 = "".join(re.findall(r"\[\^[^\]]+\]", lines[target.sub_line]))
                lines[target.sub_line] = f"{h2_marks} {canon_main}{fn2}"
            else:
                mh = _HEADING.match(lines[target.anchor_line])
                h_marks = mh.group(1) if mh else "#"
                fn_h = "".join(re.findall(r"\[\^[^\]]+\]", lines[target.anchor_line]))
                lines[target.anchor_line] = f"{h_marks} {canon_main}{fn_h} {{: #{anchor}}}"

        entries.append(TocEntry(canon_toc, level, anchor))
        primary_ln = item.lines[0]
        for extra_ln in item.lines[1:]:
            if extra_ln != primary_ln:
                lines_to_drop.add(extra_ln)
        by_line.setdefault(primary_ln, []).append((canon_toc, item.page, anchor))

    if "{:" not in lines[start]:
        lines[start] = lines[start].rstrip() + " {: #icindekiler}"

    for line_no, group in by_line.items():
        raw = lines[line_no]
        if raw.lstrip().startswith("|"):
            label, page, anchor = group[0]
            lines[line_no] = f"| {_link(label, anchor)} | {page} |"
        elif _HEADING.match(raw) and not _TOC_PAIR_LINE.match(_HEADING.match(raw).group(2).strip()):
            label, _page, anchor = group[0]
            lines[line_no] = f"**{_link(label, anchor)}**"
        else:
            lines[line_no] = "\n".join(
                f"- {_link(label, anchor)}" + (f", {page}" if page else "")
                for label, page, anchor in group
            )

    for i in range(start, end):
        if i in lines_to_drop:
            continue
        if lines[i].lstrip().startswith("|") and not _TABLE_SEP.match(lines[i].strip()):
            cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            if all(not c for c in cells):
                lines_to_drop.add(i)
            else:
                lines[i] = re.sub(r"<br\s*/?>", " ", lines[i], flags=re.I)

    kept_lines = [ln for idx, ln in enumerate(lines) if idx not in lines_to_drop]
    return _restore("\n".join(kept_lines) + ("\n" if markdown.endswith("\n") else "")), entries
# @end MD-EPUB-TOC


def nest_entries(entries: list[TocEntry]) -> list[dict]:
    roots: list[dict] = []
    stack: list[tuple[int, dict]] = []
    for entry in entries:
        node = {"title": entry.title, "href": entry.href, "children": []}
        while stack and stack[-1][0] >= entry.level:
            stack.pop()
        (stack[-1][1]["children"] if stack else roots).append(node)
        stack.append((entry.level, node))
    return roots
