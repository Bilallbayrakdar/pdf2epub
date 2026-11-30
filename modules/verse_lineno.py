"""Auto-detect manzum (numbered-verse) sections and render sequence-verified margin line numbers."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
import html
from pathlib import Path
import markdown as _md
import pypdfium2 as pdfium
import regex as re

from modules.structure_norm import unwrap_verse_counter_tables

_SECTION_SPLIT = re.compile(
    r"(?m)^(?=#\s+\S|##\s+[IVXLCDM\d]+\.\s+Bölüm\b)"
)
_ANCHOR_CHECK = re.compile(r"\{:\s*#(?:icindekiler|arka-kapak|ch-\d+)\s*\}")
_ANCHOR_SPLIT = re.compile(
    r"(?m)^(?=#{1,6}\s+[^\n]*\{:\s*#(?:icindekiler|arka-kapak|ch-\d+)\s*\})"
)
_FENCE_MASK = re.compile(r"(?m)^(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^\1[ \t]*$|\Z)")
_BOOK_HEAD_RE = re.compile(
    r"^(?:[IVXLCDM\d]+\.\s*(?:Kitap|Bölüm|Kısım|Sahne)|Kitap\s+[IVXLCDM\d]+|Bölüm\s+[IVXLCDM\d]+)\b",
    re.I,
)
_HEADING_LINE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_INDEX_LINE = re.compile(r"(?m)^[0-9.\s]*[A-ZÇĞİÖŞÜ][A-ZÇĞİÖŞÜ0-9\s()'.,/-]{1,45}:\s+.*$")
_CITATION_PAREN = re.compile(r"\([^)\n]{1,45}\)")
_FN_DEF_RE = re.compile(r"(?m)^\[\^[^\]]+\]:.*(?:\n+(?:[ \t]{2,}|\t).*)*")
_FN_REF_RE = re.compile(r"\[\^[^\]]+\]")
_CLUSTER_CAND_RE = re.compile(r"(?<!\w)[0-9ıIlOoSsZz]{1,4}(?:(?:[ \t]+|\n)[0-9ıIlOoSsZz]{1,4}){2,}(?!\w)")
_OCR_DIG_MAP = str.maketrans({"ı": "1", "I": "1", "l": "1", "o": "0", "O": "0", "s": "5", "S": "5", "z": "2", "Z": "2"})
_PDF_RIGHT_CACHE: dict[str, list[list[tuple[int, str]]]] = {}

_DIGIT_OCR = {
    "0": "[0Oo]",
    "1": "[1lIı]",
    "2": "[2Zz]",
    "3": "3",
    "4": "4",
    "5": "[5S]",
    "6": "[6G]",
    "7": "7",
    "8": "[8B]",
    "9": "9",
}


# @start MD-EPUB-VERSE
def detect_verse_step(text: str, default_step: int = 5) -> int | None:
    """Return periodic line-number step (e.g. 5) when `text` is manzum/verse, else None."""
    cleaned = _CITATION_PAREN.sub(" ", text)
    cleaned = _INDEX_LINE.sub(" ", cleaned)
    cleaned = re.sub(r"(?m)^#{1,6}\s+.*$", " ", cleaned)
    cleaned = re.sub(r"(?m)^\|.*$", " ", cleaned)
    cleaned = re.sub(r"(?<=[.,;?!])\s*<sup>\s*\d+\s*</sup>", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"<sup>\s*(\d+)\s*</sup>", r" \1 ", cleaned, flags=re.I)
    cleaned = re.sub(r"(?m)^(\s*(?:-\s*)?)\d{1,3}\.\s+", r"\1", cleaned)
    cleaned = re.sub(r"(?<!\w)(\d)[ \t]+([0Oo])(?!\w)", lambda m: m.group(1) + "0", cleaned)
    for _ in range(2):
        cleaned = re.sub(
            r"(?<!\w)(\d{1,3})[ \t]+(\d{1,3})(?!\w)",
            lambda m: (
                m.group(1) + m.group(2)
                if len(m.group(1) + m.group(2)) <= 4 and int(m.group(1) + m.group(2)) <= 2500
                else m.group(0)
            ),
            cleaned,
        )

    nums = [
        int(m.group(1))
        for m in re.finditer(r"(?<![A-Za-zÇĞİÖŞÜçğıöşü\d])(\d{1,4})(?![A-Za-zÇĞİÖŞÜçğıöşü\d.])", cleaned)
        if 1 <= int(m.group(1)) <= 2500
    ]
    if len(nums) < 5:
        return None

    deltas: Counter[int] = Counter()
    for i, a in enumerate(nums):
        for b in nums[i + 1 : i + 5]:
            if 4 <= b - a <= 20:
                deltas[b - a] += 1

    candidates = [default_step] + [d for d, _ in deltas.most_common(6) if d >= 4 and d != default_step]
    chains: dict[int, int] = {}
    for step in candidates:
        chain = 0
        for start_idx, val in enumerate(nums):
            if val % step != 0 or val > step * 6:
                continue
            cur = val
            length = 1
            for nxt in nums[start_idx + 1 :]:
                if nxt % step == 0 and cur < nxt <= cur + max(90, step * 12):
                    cur = nxt
                    length += 1
            if length > chain:
                chain = length
        chains[step] = chain

    if not chains:
        return None
    best_step = max(chains, key=lambda s: chains[s])
    for finer in sorted(chains):
        if finer < best_step and best_step % finer == 0:
            odd_hits = sum(1 for n in nums if n % finer == 0 and n % best_step != 0)
            if chains[finer] >= max(5, chains[best_step]) or (odd_hits >= 5 and chains[finer] >= 5):
                best_step = finer
                break

    best_chain = chains[best_step]
    if best_chain < 5:
        return None
    div_ratio = sum(1 for n in nums if n % best_step == 0) / len(nums)
    if best_chain < 15 and div_ratio < 0.45:
        return None
    if div_ratio < 0.30:
        return None
    if len(cleaned) > 2000 and (len(cleaned) / best_chain) > 950:
        return None
    return best_step


def _head_fuzzy(text: str) -> str:
    s = _ANCHOR_CHECK.sub(" ", text)
    s = re.sub(r"@@VFN[A-Z]+@@|<[^>]+>|[*_`·\\↓]+", " ", s)
    s = s.replace("İ", "i").replace("I", "ı").lower()
    s = s.translate(str.maketrans({"ı": "i", "ş": "s", "ğ": "g", "ü": "u", "ö": "o", "ç": "c", "â": "a", "î": "i", "û": "u", "1": "i", "0": "o"}))
    return re.sub(r"[^a-z]", "", s)


def _normalize_verse_body(body: str, drop_head_keys: set[str] | None = None) -> str:
    if drop_head_keys:
        kept_lns: list[str] = []
        for ln in body.splitlines(keepends=True):
            hm = _HEADING_LINE.match(ln.strip())
            if hm:
                hk = _head_fuzzy(hm.group(2))
                if hk in drop_head_keys or any(
                    len(rk) >= 5 and (hk == rk or (abs(len(hk) - len(rk)) <= 3 and sum(a == b for a, b in zip(hk, rk)) >= len(rk) - 2))
                    for rk in drop_head_keys
                ):
                    continue
            kept_lns.append(ln)
        body = "".join(kept_lns)
    body = re.sub(r"\s*<br\s*/?>\s*", " ", body, flags=re.I)
    # Strip blockquote markers `> ` created by Marker on indented dialogue verses
    body = re.sub(r"(?m)^[ \t]*>[ \t]*", "", body)
    # Unwrap non-digit letter/quote superscript OCR artifacts (`<sup>K</sup>ydanlara` -> `Kydanlara`, `<sup>&quot;</sup>` -> `"`)
    body = re.sub(
        r"<sup>\s*([A-Za-zÇĞİÖŞÜçğıöşü\"'“”]|&quot;|&apos;)+\s*</sup>",
        lambda m: html.unescape(re.sub(r"</?sup>", "", m.group(0)).strip()),
        body,
        flags=re.I,
    )
    # Unwrap digit/OCR-counter superscripts (`<sup>1</sup> <sup>75</sup>İlk` -> ` 1 75 İlk`)
    body = re.sub(r"<sup>\s*([\dOolIıS\s]+)\s*</sup>(?=[A-ZÇĞİÖŞÜ\"'“])", r" \1 ", body)
    body = re.sub(r"<sup>\s*([\d\s]+)\s*</sup>", r" \1 ", body)
    body = re.sub(r"[ \t]{2,}", " ", body)
    return body


@lru_cache(maxsize=4096)
def _counter_regex(target: int, clipped: bool = False, line_start_ocr: bool = False) -> re.Pattern:
    s = str(target)[1:] if clipped else str(target)
    parts = []
    for idx, ch in enumerate(s):
        if idx == 0 and ch == "2" and line_start_ocr and len(s) == 3:
            parts.append("[2Zz1lI]")
        elif len(s) == 1 and ch == "5":
            parts.append("[5S]" if line_start_ocr else "5")
        else:
            parts.append(_DIGIT_OCR[ch])
    core = r"[ \t]{0,2}".join(parts)
    if clipped:
        return re.compile(rf"(?m)^(?P<lead>[ \t]*-[ \t]+|[ \t]*)(?P<num>{core})(?=[ \t]+|[A-ZÇĞİÖŞÜ\"“'])")
    if line_start_ocr:
        return re.compile(rf"(?m)^(?P<lead>[ \t]*-[ \t]+)(?P<num>{core})(?=$|[ \t]+)")
    return re.compile(
        rf"(?:(?P<lead>^[ \t]*-[ \t]+|^[ \t]*)|(?<=[\s,.;:!?…\"”'’—\-]))"
        rf"(?P<num>{core})"
        rf"(?=$|[\s,.;:!?…\"”'’—\-]|[A-ZÇĞİÖŞÜ])",
        re.M,
    )


def _find_counter(win: str, target: int, step: int = 5, allow_clipped: bool = True) -> tuple[int, int] | None:
    """Find (span_start, span_end) of `target` in `win`."""
    candidates: list[tuple[re.Pattern, bool, int]] = [
        (_counter_regex(target), False, len(win)),
        (_counter_regex(target, line_start_ocr=True), True, len(win)),
    ]
    if allow_clipped and target >= 100:
        candidates.append((_counter_regex(target, clipped=True), False, min(len(win), 700)))

    for pat, allow_all_alpha, limit in candidates:
        sub_win = win[:limit]
        for m in pat.finditer(sub_win):
            num_txt = m.group("num")
            if not allow_all_alpha and not any(c.isdigit() for c in num_txt):
                continue
            end_pos = m.end("num")
            if end_pos < len(sub_win) and sub_win[end_pos].isalpha():
                if not num_txt[-1].isdigit():
                    continue
            # If clipped without `- ` list prefix, verify `target + step` follows to avoid eating prose digits
            if limit < len(win) and "-" not in (m.groupdict().get("lead") or ""):
                if _find_counter(win[end_pos : end_pos + 700], target + step, step, allow_clipped=False) is None:
                    continue
            start_pos = m.start("num")
            line_start = sub_win.rfind("\n", 0, start_pos) + 1
            prefix = sub_win[line_start:start_pos]
            if re.fullmatch(r"[ \t]*-[ \t]+|[ \t]*", prefix):
                start_pos = line_start
            return start_pos, end_pos
    return None


def _split_midpoint(chunk: str) -> tuple[str, str]:
    chunk = chunk.strip()
    if not chunk:
        return "", ""
    mid = len(chunk) // 2
    paras = [m.span() for m in re.finditer(r"\n\s*\n", chunk) if 0 < m.start() and m.end() < len(chunk)]
    if paras:
        s, e = min(paras, key=lambda sp: abs(sp[0] - mid))
        return chunk[:s].strip(), chunk[e:].strip()
    clauses = [m.end() for m in re.finditer(r"[.!?…,:;]\s+|\n", chunk) if 0 < m.end() < len(chunk)]
    if clauses:
        cut = min(clauses, key=lambda p: abs(p - mid))
        return chunk[:cut].strip(), chunk[cut:].strip()
    space_cuts = [m.start() for m in re.finditer(r"\s+", chunk) if 0 < m.start() < len(chunk)]
    if space_cuts:
        cut = min(space_cuts, key=lambda p: abs(p - mid))
        return chunk[:cut].strip(), chunk[cut:].strip()
    return chunk, ""


def _split_n_parts(chunk: str, n: int) -> list[str]:
    chunk = chunk.strip()
    if n <= 1 or not chunk:
        return [chunk] if chunk else []
    if n == 2:
        a, b = _split_midpoint(chunk)
        return [p for p in (a, b) if p]
    total = len(chunk)
    clauses = [m.end() for m in re.finditer(r"[.!?…,:;]\s+|\n", chunk) if 0 < m.end() < total]
    spaces = [m.start() for m in re.finditer(r"\s+", chunk) if 0 < m.start() < total]
    cuts: list[int] = [0]
    tol = max(18, total // (3 * n))
    for i in range(1, n):
        target = int(round(total * i / n))
        prev_c = cuts[-1]
        cand_cl = [p for p in clauses if p > prev_c + 4 and abs(p - target) <= tol]
        if cand_cl:
            cuts.append(min(cand_cl, key=lambda p: abs(p - target)))
        else:
            cand_sp = [p for p in spaces if p > prev_c + 1]
            if not cand_sp:
                break
            cuts.append(min(cand_sp, key=lambda p: abs(p - target)))
    cuts.append(total)
    return [chunk[a:b].strip() for a, b in zip(cuts, cuts[1:]) if chunk[a:b].strip()]


def _render_inline_md(text: str) -> str:
    rendered = _md.markdown(text).strip()
    if rendered.startswith("<p>") and rendered.endswith("</p>") and "<p>" not in rendered[3:-4]:
        return rendered[3:-4]
    return rendered


def _verse_p(ln: int | None, body: str) -> str:
    body = re.sub(r"\bVEMPTYTOKEN\b", "", body)
    body = re.sub(r"^\s*[-–>]\s+", "", body.strip())
    body = re.sub(r"\s+", " ", body).strip()
    if not body and ln is None:
        return ""
    if ln is not None:
        ln_html = f'<span class="verse-ln" aria-label="Satır {ln}">{ln}</span>'
    else:
        ln_html = '<span class="verse-ln verse-ln-empty" aria-hidden="true"></span>'
    inner = _render_inline_md(body) if body else ""
    return f'<p class="verse">{ln_html}<span class="verse-body">{inner}</span></p>'


def _emit_chunk(ln: int | None, chunk: str, out: list[str]) -> None:
    raw_blocks = [b.strip() for b in re.split(r"\n\s*\n|(?m)^(?=[ \t]*-[ \t]+)", chunk) if b.strip()]
    if not raw_blocks:
        if ln is not None:
            out.append(_verse_p(ln, ""))
        return
    pending_ln = ln
    for blk in raw_blocks:
        if _HEADING_LINE.match(blk) or blk.startswith(("![", "|", "@@VFNDEF", "\x00VFENCE")):
            out.append(blk)
        else:
            out.append(_verse_p(pending_ln, blk))
            pending_ln = None
    if pending_ln is not None:
        out.append(_verse_p(pending_ln, ""))


def _alpha_code(n: int) -> str:
    chars: list[str] = []
    val = n
    while True:
        chars.append(chr(ord("A") + (val % 26)))
        val //= 26
        if val == 0:
            break
    return "".join(reversed(chars))


def _norm_verse_letters(text: str) -> str:
    s = re.sub(r"@@VFN[A-Z]+@@|<[^>]+>", " ", text)
    s = s.replace("İ", "i").replace("I", "ı").lower()
    return re.sub(r"[^a-zçğıöşü]+", "", s)


def _ocr_int(raw: str) -> int | None:
    s = re.sub(r"[\s.]+", "", raw.strip()).translate(_OCR_DIG_MAP)
    return int(s) if s.isdigit() and 1 <= int(s) <= 5000 else None


def _parse_counter_cluster(raw: str, step: int) -> list[int] | None:
    raw_toks = raw.split()
    toks = [t.translate(_OCR_DIG_MAP) for t in raw_toks]
    if len(toks) < 3 or len(toks) > 35 or any(not t.isdigit() for t in toks):
        return None
    n = len(toks)
    memo: dict[tuple[int, int | None], list[int] | None] = {}

    def _solve(idx: int, prev: int | None) -> list[int] | None:
        if idx == n:
            return []
        state = (idx, prev)
        if state in memo:
            return memo[state]
        for span in range(1, min(4, n - idx) + 1):
            joined = "".join(toks[idx : idx + span])
            if joined[0] == "0" or len(joined) > 4:
                continue
            val = int(joined)
            if prev is None:
                if val < step or val > 5000 or val % step != 0:
                    continue
            elif val != prev + step:
                continue
            tail = _solve(idx + span, val)
            if tail is not None:
                res = [val] + tail
                memo[state] = res
                return res
        memo[state] = None
        return None

    parsed = _solve(0, None)
    return parsed if parsed is not None and len(parsed) >= 3 else None


def _scan_pdf_right_counters(pdf_path: Path | str | None) -> list[list[tuple[int, str]]]:
    if not pdf_path or not Path(pdf_path).is_file():
        return []
    key = str(Path(pdf_path).resolve())
    if key in _PDF_RIGHT_CACHE:
        return _PDF_RIGHT_CACHE[key]

    pages_out: list[list[tuple[int, str]]] = []
    pdf = pdfium.PdfDocument(key)
    try:
        for page in pdf:
            w, h = page.get_size()
            tp = page.get_textpage()
            n_chars = tp.count_chars()
            txt = tp.get_text_range(0, n_chars) if n_chars else ""
            if len(txt) != n_chars:
                continue
            verse_lns: list[tuple[float, str]] = []
            right_nums: list[tuple[int, float]] = []
            for m in re.finditer(r"[^\r\n]+", txt):
                seg = m.group(0)
                l_pad = len(seg) - len(seg.lstrip())
                s = seg.strip()
                if not s:
                    continue
                b = tp.get_charbox(m.start() + l_pad)
                x0, ym = b[0], 0.5 * (b[1] + b[3])
                if ym > 0.93 * h or ym < 0.05 * h:
                    continue
                if x0 > 0.72 * w:
                    val = _ocr_int(s)
                    if val is not None:
                        right_nums.append((val, ym))
                elif x0 < 0.65 * w and any(ch.isalpha() for ch in s):
                    verse_lns.append((ym, s))
            if right_nums and verse_lns:
                pairs: list[tuple[float, int, str]] = []
                for val, ym in right_nums:
                    best_y, best_s = min(verse_lns, key=lambda vy: abs(vy[0] - ym))
                    if abs(best_y - ym) <= 5.0:
                        pairs.append((-ym, val, best_s))
                if pairs:
                    pairs.sort()
                    pages_out.append([(val, vs) for _, val, vs in pairs])
    finally:
        pdf.close()

    _PDF_RIGHT_CACHE[key] = pages_out
    return pages_out


def _locate_verse_line_start(para: str, verse_line: str, min_idx: int = 0) -> int | None:
    sub = para[min_idx:]
    norm_chars: list[str] = []
    norm_to_sub: list[int] = []
    skip_until = -1
    for m_ph in re.finditer(r"@@VFN[A-Z]+@@|<[^>]+>", sub):
        pass
    masked_spans = [(m.start(), m.end()) for m in re.finditer(r"@@VFN[A-Z]+@@|<[^>]+>", sub)]
    sp_idx = 0
    for idx, ch in enumerate(sub):
        if idx < skip_until:
            continue
        while sp_idx < len(masked_spans) and masked_spans[sp_idx][1] <= idx:
            sp_idx += 1
        if sp_idx < len(masked_spans) and masked_spans[sp_idx][0] <= idx < masked_spans[sp_idx][1]:
            skip_until = masked_spans[sp_idx][1]
            continue
        low = "i" if ch == "İ" else ("ı" if ch == "I" else ch.lower())
        if re.match(r"[a-zçğıöşü]", low):
            norm_chars.append(low)
            norm_to_sub.append(idx)
    norm_para = "".join(norm_chars)
    target = _norm_verse_letters(verse_line)
    if len(target) < 6 or not norm_para:
        return None
    for probe_len in (22, 16, 11):
        probe = target[: min(len(target), probe_len)]
        if len(probe) < 6:
            continue
        hit = norm_para.find(probe)
        if hit >= 0:
            raw_pos = norm_to_sub[hit]
            while raw_pos > 0 and sub[raw_pos - 1] not in " \t\n":
                raw_pos -= 1
            return min_idx + raw_pos
    return None


def _relocate_right_margin_dumps(body: str, step: int, pdf_pages: list[list[tuple[int, str]]]) -> str:
    def _spread_leading_dump(m: re.Match) -> str:
        nums_raw = m.group(1)
        prose = m.group(2).strip()
        seq = _parse_counter_cluster(" ".join(nums_raw.split()), step)
        if not seq or not prose:
            return m.group(0)
        parts = _split_n_parts(prose, len(seq) + 1)
        if len(parts) < len(seq) + 1:
            return m.group(0)
        rebuilt = [parts[0]] + [f"{c} {seg}" for c, seg in zip(seq, parts[1:])]
        return " ".join(rebuilt) + "\n\n"

    body = re.sub(
        r"\A\s*((?:\d{1,4}[ \t]*\n+){3,})([A-ZÇĞİÖŞÜ\"“'‘][^\n]+)\n*",
        _spread_leading_dump,
        body,
    )
    paras = re.split(r"(\n\s*\n)", body)
    # Merge standalone counter-dump paragraphs into the preceding verse paragraph
    for pi in range(2, len(paras), 2):
        st = paras[pi].strip()
        if st and _CLUSTER_CAND_RE.fullmatch(st) and _parse_counter_cluster(st, step) is not None:
            prev_pi = next((k for k in range(pi - 2, -1, -2) if paras[k].strip() and not _HEADING_LINE.match(paras[k].strip())), None)
            if prev_pi is not None:
                paras[prev_pi] = f"{paras[prev_pi].rstrip()} {st}"
                paras[pi] = ""

    for pi in range(0, len(paras), 2):
        para = paras[pi]
        found_clusters: list[tuple[int, int, list[int]]] = []
        for m in _CLUSTER_CAND_RE.finditer(para):
            seq = _parse_counter_cluster(m.group(0), step)
            if seq is not None:
                found_clusters.append((m.start(), m.end(), seq))

        for c_start, c_end, counters in reversed(found_clusters):
            before = para[:c_start].rstrip()
            after = para[c_end:].lstrip()
            clean_para = f"{before} {after}".strip() if (before and after) else (before or after)
            if not clean_para:
                para = "\n\n".join(f"- {c} VEMPTYTOKEN" for c in counters)
                continue

            placed_positions: list[tuple[int, int]] = []
            if pdf_pages:
                para_norm = _norm_verse_letters(clean_para)
                c_set = set(counters)
                best_pg = None
                best_sc = (0, 0)
                for pg in pdf_pages:
                    ov = len({c for c, _ in pg} & c_set)
                    if ov == 0:
                        continue
                    th = sum(1 for _, vs in pg if _norm_verse_letters(vs)[:12] in para_norm)
                    if th > 0 and (ov, th) > best_sc:
                        best_sc = (ov, th)
                        best_pg = dict(pg)
                if best_pg:
                    cur_min = 0
                    for c in counters:
                        vs = best_pg.get(c)
                        pos_c = _locate_verse_line_start(clean_para, vs, cur_min) if vs else None
                        if pos_c is not None:
                            placed_positions.append((pos_c, c))
                            cur_min = pos_c + 1

            if len(placed_positions) == len(counters):
                rebuilt = clean_para
                for ins_pos, c in reversed(placed_positions):
                    rebuilt = f"{rebuilt[:ins_pos]} {c} {rebuilt[ins_pos:]}".strip()
                para = re.sub(r"[ \t]{2,}", " ", rebuilt)
            else:
                work_before = before if before else clean_para
                work_after = after if before else ""
                sent_starts = [0] + [sm.end() for sm in re.finditer(r"[.!?…]\s+", work_before) if sm.end() < len(work_before)]
                k = len(counters)
                extra_tail = ""
                if len(sent_starts) >= k:
                    picks = [sent_starts[(i * len(sent_starts)) // k] for i in range(k)]
                    inline_ctrs = counters
                else:
                    word_starts = [wm.start() for wm in re.finditer(r"\S+", work_before)]
                    if len(word_starts) >= k:
                        picks = [word_starts[(i * len(word_starts)) // k] for i in range(k)]
                        inline_ctrs = counters
                    else:
                        picks = list(word_starts)
                        inline_ctrs = counters[: len(picks)]
                        extra_tail = "\n\n" + "\n\n".join(f"- {c} VEMPTYTOKEN" for c in counters[len(picks) :])
                rebuilt = work_before
                for ins_pos, c in reversed(list(zip(picks, inline_ctrs))):
                    rebuilt = f"{rebuilt[:ins_pos]} {c} {rebuilt[ins_pos:]}".strip()
                joined = re.sub(r"[ \t]{2,}", " ", f"{rebuilt} {work_after}".strip())
                para = f"{joined}{extra_tail}" if extra_tail else joined
        if pdf_pages and para.strip():
            m_tail_one = re.search(r"(?<=[.!?:…\"”'’)\]])[ \t]+(\d{1,4})[ \t]*$", para)
            if m_tail_one and int(m_tail_one.group(1)) % step == 0:
                tc = int(m_tail_one.group(1))
                trimmed = para[: m_tail_one.start()].rstrip()
                t_norm = _norm_verse_letters(trimmed)
                for pg in pdf_pages:
                    pg_map = dict(pg)
                    if tc in pg_map and sum(1 for _, vs in pg if _norm_verse_letters(vs)[:12] in t_norm) >= 2:
                        pos_tc = _locate_verse_line_start(trimmed, pg_map[tc], 0)
                        if pos_tc is not None and pos_tc < len(trimmed) - 10:
                            para = re.sub(r"[ \t]{2,}", " ", f"{trimmed[:pos_tc]} {tc} {trimmed[pos_tc:]}").strip()
                            break
            p_norm = _norm_verse_letters(para)
            for pg in pdf_pages:
                if sum(1 for _, vs in pg if _norm_verse_letters(vs)[:12] in p_norm) < max(2, len(pg) - 1):
                    continue
                ins_list: list[tuple[int, int]] = []
                cur_min = 0
                for c, vs in pg:
                    if c % step != 0:
                        continue
                    pos_c = _locate_verse_line_start(para, vs, cur_min)
                    if pos_c is None:
                        continue
                    cur_min = pos_c + 1
                    around = para[max(0, pos_c - 30) : min(len(para), pos_c + 35)]
                    if _find_counter(around, c, step, allow_clipped=False) is None:
                        ins_list.append((pos_c, c))
                if ins_list:
                    for ins_pos, c in reversed(ins_list):
                        para = f"{para[:ins_pos]} {c} {para[ins_pos:]}".strip()
                    para = re.sub(r"[ \t]{2,}", " ", para)
        paras[pi] = para
    return "".join(paras)


# @start MD-EPUB-VERSE-SEQ
def _format_manzum_section(
    section: str,
    step: int,
    pdf_pages: list[list[tuple[int, str]]] | None = None,
    drop_head_keys: set[str] | None = None,
) -> str:
    lines = section.splitlines(keepends=True)
    head_end = 0
    sec_keys = set(drop_head_keys or ())
    while head_end < len(lines):
        s = lines[head_end].strip()
        if not s or _HEADING_LINE.match(s) or s.startswith("!["):
            if hm := _HEADING_LINE.match(s):
                hk = _head_fuzzy(hm.group(2))
                if len(hk) >= 4:
                    sec_keys.add(hk)
            head_end += 1
        else:
            break
    header = "".join(lines[:head_end])
    raw_rest = "".join(lines[head_end:])
    sec_fndefs = re.findall(r"@@VFNDEF[A-Z]+@@", raw_rest)
    raw_rest = re.sub(r"[ \t]*@@VFNDEF[A-Z]+@@[ \t]*\n*", "\n\n", raw_rest)
    body = _normalize_verse_body(raw_rest, sec_keys)
    if not body.strip():
        return section
    body = _relocate_right_margin_dumps(body, step, pdf_pages or [])

    rendered: list[str] = []
    pos = 0
    prev = 0
    current_ln: int | None = None
    n_len = len(body)

    while pos < n_len:
        expected = prev + step
        win = body[pos : min(n_len, pos + 2000)]
        hit_exp = _find_counter(win, expected, step)
        hit_nxt = _find_counter(win, expected + step, step)

        if hit_exp is not None and (hit_nxt is None or hit_exp[0] < hit_nxt[0]):
            _emit_chunk(current_ln, win[: hit_exp[0]], rendered)
            current_ln = expected
            prev = expected
            pos += hit_exp[1]
            continue

        if hit_nxt is not None:
            first_h, second_h = _split_midpoint(win[: hit_nxt[0]])
            if second_h:
                _emit_chunk(current_ln, first_h, rendered)
                _emit_chunk(expected, second_h, rendered)
            else:
                _emit_chunk(current_ln or expected, first_h, rendered)
            current_ln = expected + step
            prev = expected + step
            pos += hit_nxt[1]
            continue

        hit_nxt2 = _find_counter(win, expected + 2 * step, step)
        if hit_nxt2 is not None:
            parts3 = _split_n_parts(win[: hit_nxt2[0]], 3)
            labels3 = [current_ln, expected, expected + step]
            for lb, seg_txt in zip(labels3[: len(parts3)], parts3):
                _emit_chunk(lb, seg_txt, rendered)
            current_ln = expected + 2 * step
            prev = expected + 2 * step
            pos += hit_nxt2[1]
            continue

        resynced = False
        wide_win = body[pos : min(n_len, pos + 7500)]
        for gap_k in range(3, 23):
            cand_t = expected + gap_k * step
            hit_k = _find_counter(wide_win, cand_t, step, allow_clipped=False)
            if hit_k is None:
                continue
            after_k = wide_win[hit_k[1] : hit_k[1] + 1200]
            if (
                _find_counter(after_k, cand_t + step, step, allow_clipped=False) is not None
                or _find_counter(after_k, cand_t + 2 * step, step, allow_clipped=False) is not None
            ):
                gap_parts = _split_n_parts(wide_win[: hit_k[0]], gap_k + 1)
                gap_labels: list[int | None] = [current_ln] + [expected + j * step for j in range(gap_k)]
                for lb, seg_txt in zip(gap_labels[: len(gap_parts)], gap_parts):
                    _emit_chunk(lb, seg_txt, rendered)
                current_ln = cand_t
                prev = cand_t
                pos += hit_k[1]
                resynced = True
                break
        if resynced:
            continue

        _emit_chunk(current_ln, body[pos:], rendered)
        current_ln = None
        break

    if current_ln is not None and (not rendered or f">{current_ln}<" not in rendered[-1]):
        # Attach trailing counter to previous verse paragraph if empty tail
        rendered.append(_verse_p(current_ln, " "))

    rendered.extend(sec_fndefs)
    trail = "\n" if section.endswith("\n") else ""
    return header + "\n\n".join(r for r in rendered if r) + trail
# @end MD-EPUB-VERSE-SEQ


def format_verse_line_numbers(md: str, pdf_path: Path | str | None = None) -> str:
    """Detect manzum sections and extract sequence-verified margin line numbers into a dedicated column."""
    fences: dict[str, str] = {}

    def _stash_fence(m: re.Match) -> str:
        key = f"\x00VFENCE{len(fences)}\x00"
        fences[key] = m.group(0)
        return key

    fence_masked = _FENCE_MASK.sub(_stash_fence, md)
    unwrapped = unwrap_verse_counter_tables(fence_masked)
    placeholders: dict[str, str] = {}

    def _mask_def(m: re.Match) -> str:
        key = f"@@VFNDEF{_alpha_code(len(placeholders))}@@"
        placeholders[key] = m.group(0)
        return key

    def _mask_ref(m: re.Match) -> str:
        key = f"@@VFNREF{_alpha_code(len(placeholders))}@@"
        placeholders[key] = m.group(0)
        return key

    masked = _FN_DEF_RE.sub(_mask_def, unwrapped)
    masked = _FN_REF_RE.sub(_mask_ref, masked)

    head_counts: Counter[str] = Counter()
    for ln in masked.splitlines():
        if hm := _HEADING_LINE.match(ln.strip()):
            ct = _ANCHOR_CHECK.sub("", hm.group(2)).strip()
            if not _BOOK_HEAD_RE.match(ct):
                hk = _head_fuzzy(ct)
                if len(hk) >= 4:
                    head_counts[hk] += 1
    rep_head_keys = {k for k, cnt in head_counts.items() if cnt >= 2}

    splitter = _ANCHOR_SPLIT if _ANCHOR_CHECK.search(masked) else _SECTION_SPLIT
    parts = [p for p in splitter.split(masked) if p]
    if not parts:
        rendered = unwrapped
    else:
        pdf_pages = _scan_pdf_right_counters(pdf_path)
        out: list[str] = []
        for part in parts:
            if '<p class="verse">' in part:
                out.append(part)
                continue
            step = detect_verse_step(part)
            if step is not None:
                out.append(_format_manzum_section(part, step, pdf_pages, rep_head_keys))
            else:
                out.append(part)
        rendered = "".join(out)
    for key, orig in placeholders.items():
        rendered = rendered.replace(key, orig)
    for key, orig in fences.items():
        rendered = rendered.replace(key, orig)
    return rendered
# @end MD-EPUB-VERSE
