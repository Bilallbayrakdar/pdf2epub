"""Structured BookIR schema, JSON round-trip, and geometry-aligned book assembler."""
from __future__ import annotations

import gc
import io
import json
import os
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median
from typing import Any, Literal, Union

import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageStat

from modules.cover_extract import extract_book_cover
from modules.pdf_ir_extract import (
    PageGeom,
    StyledSpan,
    SupAnchor,
    VisualLine,
    extract_page_geoms,
)
from modules.pdf_layout import BookLayoutProfile, _BLANK_PLACEHOLDER_RE, _DIVISION_LABEL_RE, extract_book_layout, fuzzy_layout_key

# @start PDF-IR-MODEL
SCHEMA_VERSION = 1

_HEADER_TAG_RE = re.compile(r"<header>[\s\S]*?</header>", re.IGNORECASE)
_FOOTER_TAG_RE = re.compile(r"<footer>[\s\S]*?</footer>", re.IGNORECASE)
_INLINE_MD_RE = re.compile(
    r"(\*\*[^*]+\*\*|\*[^*\n]+\*|<sup>[^<]+</sup>|\[\^([^\]]+)\])"
)
_BARE_PAGE_NUM_RE = re.compile(r"^\s*(?:\d{1,4}|[ivxlcdmıIVXLCDM]{1,7})\s*$")
_FOOTNOTE_LINE_RE = re.compile(r"^\s*(?:(\d{1,3})[.)]?\s+|(\*{1,3}|[†‡§]|[•·]{1,3})(?:\s+|(?=[A-ZÇĞİÖŞÜ])))(.+)$")
_FN_OCR_SYM_RE = re.compile(r"^\s*(\*{1,3}|[†‡§]|[•·]{1,3}|(?:,\.{1,2}){1,2}|\.{2,6})\s+(.+)$")
_FN_ABBREV_RE = re.compile(r"(?:^|\W)(?:s|p|pp|no|c|vol|bkz|krş|st|dr|mr|mrs|vs|vd|fig|ch|böl)\.$", re.I)
_FN_INLINE_PUNCT_RE = re.compile(r"(?<=[.!?,;:\"”'’)\]])(\d{1,3})(?=(?:\s|$|[,.;:!?)\]”\"’—–-]))")
_FN_INLINE_WORD_RE = re.compile(r"(?<=[a-zçğıöşü]{2})(\d{1,3})(?=(?:\s|$|[,.;:!?)\]”\"’—–-]))")
_FN_INLINE_SYM_RE = re.compile(r"(\*{1,3}|[†‡§]|··|••)")
_FN_INLINE_DOT_RE = re.compile(r"(?:(?<=[.!?,;:\"”'’)\]])\s*|(?<=\w))([·•])(?=(?:\s|$|[,.;:!?)\]”\"’—–-]))")
_FN_INLINE_COMMA_DOT_RE = re.compile(r"(?<=[.!?:\"”'’])\s*(,\.{1,2})(?=(?:\s|$))")
_FN_CONT_START_RE = re.compile(r"^(?:[a-zçğıöşü(\-–—]|Bölüm|Chapter|ve\s|s\.|p\.|pp\.|vd\.|ile\s|için\s)")
_FN_MONTH_FOLLOW_RE = re.compile(
    r"^\s*(?:Ocak|Şubat|Mart|Nisan|Mayıs|Haziran|Temmuz|Ağustos|Eylül|Ekim|Kasım|Aralık"
    r"|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b",
    re.I,
)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_HTML_TR_RE = re.compile(r"<tr\b[^>]*>([\s\S]*?)</tr>", re.IGNORECASE)
_HTML_CELL_RE = re.compile(r"<(th|td)\b[^>]*>([\s\S]*?)</\1>", re.IGNORECASE)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_TRAILING_HYPHEN_RE = re.compile(r"([A-Za-zÇĞİÖŞÜçğıöşü])[-‐‑\u00ad\x02]\s*$")
_SENTENCE_END_RE = re.compile(r'[.!?…:"”»\)\]]\s*$')
_TOC_PAGE_NUM_RE = re.compile(r"^(.*?)\s*[\.\s·…]{2,}\s*(\d{1,4}|[ivxlcdmIVXLCDM]{1,7})\s*$")
_TOC_SPACE_NUM_RE = re.compile(r"^(.*\S)\s+(\d{1,4}|[ivxlcdmIVXLCDM]{1,7})\s*$")
_FOLD_TRANS = str.maketrans("çğıİöşüâîûÇĞÖŞÜÂÎÛ", "cgiiosuaiucgosuaiu")


@dataclass
class TextRun:
    text: str
    italic: bool = False
    bold: bool = False
    sup: bool = False
    footnote_ref: str | None = None
    href: str | None = None


@dataclass
class VerseLine:
    line_num: int | None
    runs: list[TextRun]


@dataclass
class HeadingBlock:
    level: int
    text: str
    id: str | None = None
    kind: Literal["heading"] = "heading"


@dataclass
class ParagraphBlock:
    runs: list[TextRun]
    role: str = "body"
    kind: Literal["paragraph"] = "paragraph"


@dataclass
class StanzaBlock:
    lines: list[VerseLine]
    kind: Literal["stanza"] = "stanza"


@dataclass
class TableBlock:
    headers: list[str]
    rows: list[list[str]]
    kind: Literal["table"] = "table"


@dataclass
class FigureBlock:
    src: str
    alt: str = ""
    caption: str = ""
    kind: Literal["figure"] = "figure"


Block = Union[HeadingBlock, ParagraphBlock, StanzaBlock, TableBlock, FigureBlock]


@dataclass
class FootnoteDef:
    id: str
    marker: str
    runs: list[TextRun]


@dataclass
class TocEntry:
    title: str
    level: int
    section_id: str
    target_id: str | None = None
    page_label: str = ""


@dataclass
class Section:
    id: str
    title: str
    subtitle: str = ""
    level: int = 1
    kind: str = "chapter"
    blocks: list[Block] = field(default_factory=list)
    footnotes: list[FootnoteDef] = field(default_factory=list)


@dataclass
class BookMetadata:
    title: str
    author: str = ""
    language: str = "tr"
    identifier: str = ""
    publisher: str = ""
    translator: str = ""
    cover_image: str | None = None


@dataclass
class BookIR:
    schema_version: int
    metadata: BookMetadata
    toc: list[TocEntry]
    sections: list[Section]
    figures: list[str] = field(default_factory=list)


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFC", s).replace("\x02", "").replace("\u00ad", "")
    s = s.translate(_FOLD_TRANS).lower()
    return re.sub(r"[^a-z0-9]+", "", s)


def _norm_key(s: str) -> str:
    return re.sub(r"\s+", " ", _fold(s)).strip()


def _parse_run(d: dict[str, Any]) -> TextRun:
    return TextRun(
        text=d["text"],
        italic=bool(d.get("italic", False)),
        bold=bool(d.get("bold", False)),
        sup=bool(d.get("sup", False)),
        footnote_ref=d.get("footnote_ref"),
        href=d.get("href"),
    )


def _parse_block(d: dict[str, Any]) -> Block:
    k = d["kind"]
    if k == "heading":
        return HeadingBlock(level=int(d["level"]), text=d["text"], id=d.get("id"))
    if k == "paragraph":
        return ParagraphBlock(runs=[_parse_run(r) for r in d["runs"]], role=d.get("role", "body"))
    if k == "stanza":
        return StanzaBlock(
            lines=[
                VerseLine(line_num=ln.get("line_num"), runs=[_parse_run(r) for r in ln["runs"]])
                for ln in d["lines"]
            ]
        )
    if k == "table":
        return TableBlock(headers=list(d["headers"]), rows=[list(r) for r in d["rows"]])
    if k == "figure":
        return FigureBlock(src=d["src"], alt=d.get("alt", ""), caption=d.get("caption", ""))
    raise ValueError(f"Unknown block kind: {k}")


def save_ir(ir: BookIR, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(asdict(ir), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_ir(path: Path) -> BookIR:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    meta_d = d["metadata"]
    metadata = BookMetadata(
        title=meta_d["title"],
        author=meta_d.get("author", ""),
        language=meta_d.get("language", "tr"),
        identifier=meta_d.get("identifier", ""),
        publisher=meta_d.get("publisher", ""),
        translator=meta_d.get("translator", ""),
        cover_image=meta_d.get("cover_image"),
    )
    toc = [
        TocEntry(
            title=t["title"],
            level=int(t["level"]),
            section_id=t["section_id"],
            target_id=t.get("target_id"),
            page_label=t.get("page_label", ""),
        )
        for t in d.get("toc", [])
    ]
    sections = [
        Section(
            id=s["id"],
            title=s["title"],
            subtitle=s.get("subtitle", ""),
            level=int(s.get("level", 1)),
            kind=s.get("kind", "chapter"),
            blocks=[_parse_block(b) for b in s.get("blocks", [])],
            footnotes=[
                FootnoteDef(
                    id=fn["id"],
                    marker=fn["marker"],
                    runs=[_parse_run(r) for r in fn["runs"]],
                )
                for fn in s.get("footnotes", [])
            ],
        )
        for s in d.get("sections", [])
    ]
    return BookIR(
        schema_version=int(d.get("schema_version", SCHEMA_VERSION)),
        metadata=metadata,
        toc=toc,
        sections=sections,
        figures=list(d.get("figures", [])),
    )


def _runs_to_md(runs: list[TextRun]) -> str:
    parts: list[str] = []
    for r in runs:
        t = r.text
        if r.footnote_ref:
            parts.append(f"[^{r.footnote_ref}]")
            continue
        if r.sup:
            t = f"<sup>{t}</sup>"
        if r.bold and r.italic:
            t = f"***{t}***"
        elif r.bold:
            t = f"**{t}**"
        elif r.italic:
            t = f"*{t}*"
        if r.href:
            t = f"[{t}]({r.href})"
        parts.append(t)
    return "".join(parts)


def export_markdown(ir: BookIR) -> str:
    """Export BookIR to clean human-readable Markdown for inspection."""
    out: list[str] = [f"# {ir.metadata.title}", ""]
    if ir.metadata.author:
        out.append(f"*{ir.metadata.author}*")
        out.append("")
    for sec in ir.sections:
        prefix = "#" * max(1, min(6, sec.level))
        out.append(f"{prefix} {sec.title}")
        if sec.subtitle:
            out.append(f"*{sec.subtitle}*")
        out.append("")
        for blk in sec.blocks:
            if isinstance(blk, HeadingBlock):
                out.append(f"{'#' * max(1, min(6, blk.level))} {blk.text}")
                out.append("")
            elif isinstance(blk, ParagraphBlock):
                txt = _runs_to_md(blk.runs).strip()
                if txt:
                    out.append(f"> {txt}" if blk.role == "quote" else txt)
                    out.append("")
            elif isinstance(blk, StanzaBlock):
                for vl in blk.lines:
                    num = f"{vl.line_num} " if vl.line_num is not None else ""
                    out.append(f"{num}{_runs_to_md(vl.runs).rstrip()}  ")
                out.append("")
            elif isinstance(blk, TableBlock):
                if blk.headers:
                    out.append("| " + " | ".join(blk.headers) + " |")
                    out.append("| " + " | ".join("---" for _ in blk.headers) + " |")
                for row in blk.rows:
                    out.append("| " + " | ".join(row) + " |")
                out.append("")
            elif isinstance(blk, FigureBlock):
                out.append(f"![{blk.alt}]({blk.src})")
                if blk.caption:
                    out.append(f"*{blk.caption}*")
                out.append("")
        for fn in sec.footnotes:
            out.append(f"[^{fn.id}]: {_runs_to_md(fn.runs).strip()}")
        if sec.footnotes:
            out.append("")
    return "\n".join(out).rstrip() + "\n"


def _parse_inline_md(text: str) -> list[TextRun]:
    runs: list[TextRun] = []
    pos = 0
    for m in _INLINE_MD_RE.finditer(text):
        if m.start() > pos:
            runs.append(TextRun(text=text[pos : m.start()]))
        tok = m.group(0)
        if tok.startswith("**") and tok.endswith("**"):
            runs.append(TextRun(text=tok[2:-2], bold=True))
        elif tok.startswith("*") and tok.endswith("*"):
            runs.append(TextRun(text=tok[1:-1], italic=True))
        elif tok.startswith("<sup>") and tok.endswith("</sup>"):
            runs.append(TextRun(text=tok[5:-6], sup=True))
        elif tok.startswith("[^") and tok.endswith("]"):
            runs.append(TextRun(text=m.group(2), sup=True))
        pos = m.end()
    if pos < len(text):
        runs.append(TextRun(text=text[pos:]))
    return [r for r in runs if r.text]


def _word_sim(a: str, b: str) -> float:
    fa, fb = _fold(a), _fold(b)
    if not fa or not fb:
        return 0.0
    if fa == fb:
        return 1.0
    if fa in fb or fb in fa:
        return 0.85
    return SequenceMatcher(None, fa, fb).ratio()


def _tokenize_ocr_verse(ocr_text: str, expected_counters: set[int]) -> list[tuple[str, bool]]:
    """Flatten OCR verse text into (token, italic) pairs while stripping inline margin counters."""
    cleaned = _HEADER_TAG_RE.sub("", ocr_text)
    cleaned = _FOOTER_TAG_RE.sub("", cleaned)
    tokens: list[tuple[str, bool]] = []
    for raw_ln in cleaned.splitlines():
        s = raw_ln.strip()
        if not s or _BARE_PAGE_NUM_RE.match(s) or _MD_HEADING_RE.match(s):
            continue
        # Strip leading margin counter printed inside OCR stream
        m = re.match(r"^(\d{1,4})\s+(.+)$", s)
        if m and int(m.group(1)) in expected_counters:
            s = m.group(2).strip()
        for run in _parse_inline_md(s):
            for w in run.text.split():
                # Strip stray inline margin numbers matching page's known counters
                if w.isdigit() and int(w) in expected_counters:
                    continue
                tokens.append((w, run.italic))
    return tokens


def _tokens_to_runs(toks: list[tuple[str, bool]]) -> list[TextRun]:
    if not toks:
        return []
    runs: list[TextRun] = []
    cur_words: list[str] = [toks[0][0]]
    cur_it = toks[0][1]
    for w, it in toks[1:]:
        if it == cur_it:
            cur_words.append(w)
        else:
            runs.append(TextRun(text=" ".join(cur_words) + " ", italic=cur_it))
            cur_words = [w]
            cur_it = it
    runs.append(TextRun(text=" ".join(cur_words), italic=cur_it))
    return runs


def project_ocr_to_verse_lines(
    ocr_text: str,
    visual_lines: list[VisualLine] | tuple[VisualLine, ...],
) -> list[StanzaBlock]:
    """Align unwrapped OCR tokens monotonically onto PDF physical VisualLines via DP."""
    vlines = [vl for vl in visual_lines if vl.text.strip()]
    if not vlines:
        return []
    expected_counters = {vl.margin_counter for vl in vlines if vl.margin_counter is not None}
    tokens = _tokenize_ocr_verse(ocr_text, expected_counters)
    if not tokens:
        return []

    k_lines = len(vlines)
    n_toks = len(tokens)
    if k_lines == 1 or n_toks <= k_lines:
        # Degenerate small input: 1 line or fewer tokens than lines
        stanza_lines: list[VerseLine] = []
        for idx, vl in enumerate(vlines):
            if idx < n_toks:
                seg = tokens[idx:] if idx == k_lines - 1 else [tokens[idx]]
                stanza_lines.append(VerseLine(line_num=vl.margin_counter, runs=_tokens_to_runs(seg)))
        return [StanzaBlock(lines=stanza_lines)] if stanza_lines else []

    # Precompute folded token lengths and prefix sums
    tok_lens = [len(w) for w, _ in tokens]
    pref_len = [0] * (n_toks + 1)
    for idx, ln_v in enumerate(tok_lens):
        pref_len[idx + 1] = pref_len[idx] + ln_v + 1

    v_words = [vl.text.split() for vl in vlines]
    v_first = [ws[0] if ws else "" for ws in v_words]
    v_last = [ws[-1] if ws else "" for ws in v_words]
    v_nwords = [max(1, len(ws)) for ws in v_words]
    v_clens = [max(4, len(vl.text.strip())) for vl in vlines]

    # Monotone DP: dp[i][j] = min cost to align first i visual lines to first j OCR tokens
    inf = 1e9
    dp = [[inf] * (n_toks + 1) for _ in range(k_lines + 1)]
    back = [[0] * (n_toks + 1) for _ in range(k_lines + 1)]
    dp[0][0] = 0.0

    for i in range(k_lines):
        rem_lines = k_lines - i - 1
        target_w = v_nwords[i]
        target_c = v_clens[i]
        f_ref = v_first[i]
        l_ref = v_last[i]
        max_span = max(target_w + 10, (n_toks // max(1, k_lines)) * 2 + 12)

        for j0 in range(i, n_toks - rem_lines):
            base = dp[i][j0]
            if base >= inf * 0.5:
                continue
            first_pen = 1.0 - _word_sim(tokens[j0][0], f_ref)
            hi = min(n_toks - rem_lines, j0 + max_span)
            for j1 in range(j0 + 1, hi + 1):
                seg_c = pref_len[j1] - pref_len[j0] - 1
                len_pen = abs(seg_c - target_c) / float(target_c)
                wc_pen = abs((j1 - j0) - target_w) / float(max(2, target_w))
                last_pen = 1.0 - _word_sim(tokens[j1 - 1][0], l_ref)
                cost = base + 2.5 * first_pen + 2.5 * last_pen + 1.4 * len_pen + 0.5 * wc_pen
                if cost < dp[i + 1][j1]:
                    dp[i + 1][j1] = cost
                    back[i + 1][j1] = j0

    # Backtrack optimal split points
    splits: list[tuple[int, int]] = []
    cur = n_toks
    for i in range(k_lines, 0, -1):
        prev = back[i][cur]
        splits.append((prev, cur))
        cur = prev
    splits.reverse()

    # Compute positive downward steps between consecutive lines (PDF Y increases upward)
    steps = [vlines[i].bbox[1] - vlines[i + 1].bbox[1] for i in range(k_lines - 1)]
    pos_steps = [s for s in steps if s > 2.0]
    med_step = median(pos_steps) if pos_steps else 14.0

    stanzas: list[StanzaBlock] = []
    cur_lines: list[VerseLine] = []
    # Also promote OCR-leading multiple-of-5 counters when PageGeom missed one (e.g. '5 yoldaşlarına...')
    known_nums = sorted(c for c in expected_counters if c > 0)
    for i, (j0, j1) in enumerate(splits):
        vl = vlines[i]
        seg_toks = list(tokens[j0:j1])
        lnum = vl.margin_counter
        if lnum is None and len(seg_toks) >= 2 and seg_toks[0][0].isdigit():
            cand = int(seg_toks[0][0])
            if cand > 0 and cand % 5 == 0 and cand not in expected_counters:
                if not known_nums or cand <= max(known_nums) + 10:
                    lnum = cand
                    seg_toks = seg_toks[1:]
        cur_lines.append(VerseLine(line_num=lnum, runs=_tokens_to_runs(seg_toks)))
        if i + 1 < k_lines and steps[i] > med_step * 1.35:
            stanzas.append(StanzaBlock(lines=cur_lines))
            cur_lines = []
    if cur_lines:
        stanzas.append(StanzaBlock(lines=cur_lines))
    return stanzas


def _insert_callout_in_runs(
    runs: list[TextRun], target_word: str, fn: FootnoteDef
) -> list[TextRun] | None:
    """Insert a superscript footnote_ref run right after the best matching target_word."""
    tf = _fold(target_word)
    if not tf:
        return None
    best_ri = -1
    best_end = -1
    best_score = 0.0
    for ri, r in enumerate(runs):
        if r.footnote_ref:
            continue
        for m in re.finditer(r"[A-Za-zÇĞİÖŞÜçğıöşü0-9'’]+", r.text):
            sc = _word_sim(m.group(0), target_word)
            if sc > best_score:
                best_score = sc
                best_ri = ri
                best_end = m.end()
    if best_ri < 0 or best_score < 0.72:
        return None

    r = runs[best_ri]
    before = r.text[:best_end]
    after = r.text[best_end:]
    new_runs = list(runs[:best_ri])
    if before:
        new_runs.append(TextRun(text=before, italic=r.italic, bold=r.bold, sup=r.sup, href=r.href))
    new_runs.append(TextRun(text=fn.marker, sup=True, footnote_ref=fn.id))
    if after:
        new_runs.append(TextRun(text=after, italic=r.italic, bold=r.bold, sup=r.sup, href=r.href))
    new_runs.extend(runs[best_ri + 1 :])
    return new_runs


def _norm_fn_symbol(sym: str) -> str:
    s = sym.strip()
    if s in ("†", "‡", "§"):
        return s
    if s in ("***", "•••", "···"):
        return "***"
    if s in ("**", "••", "··") or (set(s) <= {".", ","} and len(s) >= 4):
        return "**"
    return "*"


def _normalize_page_footnotes(
    cur_footnotes: list[FootnoteDef],
    page_raw_fns: list[tuple[str, list[TextRun]]],
    sec_counter: int,
) -> list[FootnoteDef]:
    """Assign chapter-scoped sequential FootnoteDefs, merging wrapped false-splits and repairing OCR digit glitches."""
    prev_num = 0
    for f in reversed(cur_footnotes):
        if f.marker.isdigit():
            prev_num = int(f.marker)
            break

    nums = [int(mk.strip()) if mk.strip().isdigit() else None for mk, _ in page_raw_fns]
    page_defs: list[FootnoteDef] = []
    seen_stars = 0

    for i, (raw_mk, fn_runs) in enumerate(page_raw_fns):
        mk = raw_mk.strip()
        if not mk:
            if cur_footnotes:
                cur_footnotes[-1].runs = _dehyphenate_join(cur_footnotes[-1].runs, fn_runs)
            continue

        if mk.isdigit() and prev_num > 0 and cur_footnotes:
            n = int(mk)
            next_n = next((nums[j] for j in range(i + 1, len(nums)) if nums[j] is not None), None)
            is_page_reset = i == 0 and n == 1 and next_n in (None, 2)
            out_of_seq = (n <= prev_num or n > prev_num + 8) and not is_page_reset
            if out_of_seq:
                txt0 = "".join(r.text for r in fn_runs).lstrip()
                if next_n == prev_num + 1 or _FN_CONT_START_RE.match(txt0):
                    # Wrapped continuation line mistakenly split on a leading number (e.g. "4. Bölüm...", "130 (1645).")
                    sep = ". " if txt0.startswith(("Bölüm", "Chapter")) else " "
                    merged = [TextRun(text=f"{mk}{sep}")] + fn_runs
                    cur_footnotes[-1].runs = _dehyphenate_join(cur_footnotes[-1].runs, merged)
                    continue
                if (
                    (next_n == prev_num + 2 or (next_n is None and prev_num >= 10 and abs(n - (prev_num + 1)) <= 3))
                    and txt0
                    and not txt0[0].islower()
                ):
                    # Sandwiched or page-tail OCR single-digit misread (e.g. 104 -> 103 -> 106 => 105)
                    n = prev_num + 1
                    mk = str(n)
            prev_num = n
        elif mk.isdigit():
            prev_num = int(mk)
        elif mk in ("*", "**", "***"):
            # Disambiguate repeated '*' on the same page when OCR flattened '**' to '•'
            if mk == "*" and seen_stars > 0:
                mk = "*" * min(3, seen_stars + 1)
            seen_stars = max(seen_stars, len(mk))

        fn_num = len(cur_footnotes) + 1
        fdef = FootnoteDef(id=f"fn-{sec_counter}-{fn_num}", marker=mk or str(fn_num), runs=fn_runs)
        cur_footnotes.append(fdef)
        page_defs.append(fdef)

    return page_defs


def recover_footnote_callouts(
    blocks: list[Block],
    footnotes: list[FootnoteDef],
    sup_anchors: list[SupAnchor] | tuple[SupAnchor, ...],
) -> list[Block]:
    """Monotonic tiered footnote callout tracer combining explicit sup runs, inline markers, and PDF SupAnchors."""
    if not footnotes:
        return blocks

    # Collect run containers in reading order (skip headings, tables, figures, TOC entries)
    containers: list[list[TextRun]] = []
    for blk in blocks:
        if isinstance(blk, ParagraphBlock) and blk.role != "toc_entry":
            containers.append(blk.runs)
        elif isinstance(blk, StanzaBlock):
            for vl in blk.lines:
                containers.append(vl.runs)

    already_linked: set[str] = {
        r.footnote_ref for runs in containers for r in runs if r.footnote_ref
    }
    pending = [fn for fn in footnotes if fn.id not in already_linked]
    if not pending or not containers:
        return blocks

    target_markers = {fn.marker for fn in pending}
    has_num = any(m.isdigit() for m in target_markers)
    has_sym = any(not m.isdigit() for m in target_markers)

    # Candidate tuple: (flat_pos, ci, ri, start, end, marker, score)
    # start == end means insert without deleting text (SupAnchor); start < end replaces r.text[start:end].
    cands: list[tuple[int, int, int, int, int, str, int]] = []
    flat_pos = 0
    last_ci = len(containers) - 1

    for ci, runs in enumerate(containers):
        for ri, r in enumerate(runs):
            rlen = len(r.text)
            if r.footnote_ref:
                flat_pos += rlen
                continue

            # Tier 1: explicit superscript run
            if r.sup:
                mk = r.text.strip()
                if mk in ("•", "·") and "*" in target_markers:
                    mk = "*"
                elif mk in ("••", "··") and "**" in target_markers:
                    mk = "**"
                if mk in target_markers:
                    cands.append((flat_pos, ci, ri, 0, rlen, mk, 100))
                flat_pos += rlen
                continue

            txt = r.text
            # Tier 2a: inline numeric marker attached after punctuation (or cross-run after punctuation)
            if has_num:
                for m in _FN_INLINE_PUNCT_RE.finditer(txt):
                    mk = m.group(1)
                    if mk not in target_markers:
                        continue
                    s, e = m.start(1), m.end(1)
                    pchar = txt[s - 1]
                    if s >= 2 and pchar in ".," and txt[s - 2].isdigit():
                        continue
                    if pchar == "." and _FN_ABBREV_RE.search(txt[:s]):
                        continue
                    after = txt[e:]
                    if after[:1] in ".-–—" and len(after) > 1 and after[1].isdigit():
                        continue
                    if pchar in "\"“'‘" and after[:1] in "\"”'’":
                        continue
                    cands.append((flat_pos + s, ci, ri, s, e, mk, 85))

                # Cross-run boundary: previous run ended with punctuation, this run starts with marker digits
                if ri > 0 and runs[ri - 1].text:
                    prev_t = runs[ri - 1].text
                    if prev_t[-1] in ".!?,;:\"”'’)]" and not (len(prev_t) >= 2 and prev_t[-1] in ".," and prev_t[-2].isdigit()):
                        m0 = re.match(r"^(\d{1,3})(?=(?:\s|$|[,.;:!?)\]”\"’—–-]))", txt)
                        if m0 and m0.group(1) in target_markers:
                            if not (prev_t[-1] == "." and _FN_ABBREV_RE.search(prev_t)):
                                after = txt[m0.end(1):]
                                if not (after[:1] in ".-–—" and len(after) > 1 and after[1].isdigit()):
                                    cands.append((flat_pos, ci, ri, 0, m0.end(1), m0.group(1), 85))

                # Tier 2b: inline numeric marker glued directly to lowercase word end
                for m in _FN_INLINE_WORD_RE.finditer(txt):
                    mk = m.group(1)
                    if mk not in target_markers:
                        continue
                    s, e = m.start(1), m.end(1)
                    after = txt[e:]
                    if after[:1] in ".-–—" and len(after) > 1 and after[1].isdigit():
                        continue
                    if _FN_MONTH_FOLLOW_RE.match(after):
                        continue
                    cands.append((flat_pos + s, ci, ri, s, e, mk, 70))

            # Tier 2c: inline symbol markers (*, **, ***, †, ‡, §) and OCR-degraded star dots (·, ··, •, ,.)
            if has_sym:
                used_spans: list[tuple[int, int]] = []
                for m in _FN_INLINE_SYM_RE.finditer(txt):
                    raw_s = m.group(1)
                    mk = _norm_fn_symbol(raw_s)
                    if mk in target_markers:
                        sc = 84 if raw_s[0] in "*†‡§" else 78
                        cands.append((flat_pos + m.start(1), ci, ri, m.start(1), m.end(1), mk, sc))
                        used_spans.append((m.start(1), m.end(1)))
                if "*" in target_markers:
                    for m in _FN_INLINE_DOT_RE.finditer(txt):
                        s, e = m.start(1), m.end(1)
                        if any(us <= s < ue for us, ue in used_spans):
                            continue
                        cands.append((flat_pos + s, ci, ri, s, e, "*", 75))
                        used_spans.append((s, e))
                    for m in _FN_INLINE_COMMA_DOT_RE.finditer(txt):
                        s, e = m.start(1), m.end(1)
                        if any(us <= s < ue for us, ue in used_spans):
                            continue
                        cands.append((flat_pos + s, ci, ri, s, e, "*", 65))

            flat_pos += rlen

    # Tier 3: PDF charbox SupAnchor prev_word candidates (for OCR-dropped callouts)
    if sup_anchors:
        for anc in sup_anchors:
            anc_mks = (
                [anc.marker]
                if anc.marker in target_markers
                else ([pending[0].marker] if len(pending) == 1 and len(sup_anchors) == 1 else [])
            )
            if not anc_mks or not _fold(anc.prev_word):
                continue
            cur_pos = 0
            for ci, runs in enumerate(containers):
                for ri, r in enumerate(runs):
                    rlen = len(r.text)
                    if not r.footnote_ref and not r.sup:
                        is_trailing_hyphen = (
                            ci == last_ci
                            and ri == len(runs) - 1
                            and bool(_TRAILING_HYPHEN_RE.search(r.text))
                        )
                        for m in re.finditer(r"[A-Za-zÇĞİÖŞÜçğıöşü0-9'’]+", r.text):
                            if is_trailing_hyphen and m.end() >= len(r.text.rstrip()) - 1:
                                continue
                            if _word_sim(m.group(0), anc.prev_word) >= 0.78:
                                for mk in anc_mks:
                                    cands.append((cur_pos + m.end(), ci, ri, m.end(), m.end(), mk, 45))
                    cur_pos += rlen

    if not cands:
        return blocks

    # Monotonic DP alignment: strictly increasing flat_pos across ordered pending footnotes
    cands.sort(key=lambda c: (c[0], -c[6]))
    m_len, n_len = len(pending), len(cands)
    prev_strict = [0] * n_len
    for j in range(n_len):
        k = j - 1
        while k >= 0 and cands[k][0] >= cands[j][0]:
            k -= 1
        prev_strict[j] = k + 1  # 1-based DP column index

    dp: list[list[tuple[int, int]]] = [[(0, 0)] * (n_len + 1) for _ in range(m_len + 1)]
    choice: list[list[int]] = [[0] * (n_len + 1) for _ in range(m_len + 1)]  # 0=skip cand, 1=skip fn, 2=match

    for i in range(1, m_len + 1):
        fn_mk = pending[i - 1].marker
        for j in range(1, n_len + 1):
            best = dp[i][j - 1]
            ch = 0
            if dp[i - 1][j] > best:
                best = dp[i - 1][j]
                ch = 1
            if cands[j - 1][5] == fn_mk:
                ps = prev_strict[j - 1]
                sc_prev, cnt_prev = dp[i - 1][ps]
                cand_val = (sc_prev + cands[j - 1][6], cnt_prev + 1)
                if cand_val > best:
                    best = cand_val
                    ch = 2
            dp[i][j] = best
            choice[i][j] = ch

    matched: list[tuple[FootnoteDef, tuple[int, int, int, int, int, str, int]]] = []
    i, j = m_len, n_len
    while i > 0 and j > 0:
        ch = choice[i][j]
        if ch == 2:
            matched.append((pending[i - 1], cands[j - 1]))
            j = prev_strict[j - 1]
            i -= 1
        elif ch == 1:
            i -= 1
        else:
            j -= 1

    if not matched:
        return blocks

    # Apply matched edits in reverse order of (ci, ri, start) so offsets stay valid
    edits_by_run: dict[tuple[int, int], list[tuple[int, int, FootnoteDef]]] = {}
    for fn, (_, ci, ri, s, e, _, _) in matched:
        edits_by_run.setdefault((ci, ri), []).append((s, e, fn))

    for (ci, ri), edits in sorted(edits_by_run.items(), reverse=True):
        runs = containers[ci]
        r = runs[ri]
        edits.sort(key=lambda x: x[0])
        if len(edits) == 1 and edits[0][0] == 0 and edits[0][1] == len(r.text) and r.sup:
            runs[ri] = TextRun(text=edits[0][2].marker, sup=True, footnote_ref=edits[0][2].id)
            continue
        pieces: list[TextRun] = []
        cursor = 0
        for s, e, fn in edits:
            if s > cursor:
                pieces.append(TextRun(text=r.text[cursor:s], italic=r.italic, bold=r.bold, sup=r.sup, href=r.href))
            pieces.append(TextRun(text=fn.marker, sup=True, footnote_ref=fn.id))
            cursor = e
        if cursor < len(r.text):
            pieces.append(TextRun(text=r.text[cursor:], italic=r.italic, bold=r.bold, sup=r.sup, href=r.href))
        runs[ri : ri + 1] = pieces

    return blocks


def _strip_running_header(text: str, running_keys: set[str]) -> bool:
    nk = _norm_key(text)
    if not nk:
        return True
    if _BARE_PAGE_NUM_RE.match(text):
        return True
    if nk in running_keys:
        return True
    return len(text) <= 95 and fuzzy_layout_key(text) in running_keys


def _split_ocr_body_and_footnotes(
    ocr_text: str, running_keys: set[str], has_fn_rule: bool
) -> tuple[list[str], list[tuple[str, str]]]:
    """Partition an OCR page into clean body lines and (marker, text) footnotes."""
    txt = _HEADER_TAG_RE.sub("", ocr_text)
    txt = _FOOTER_TAG_RE.sub("", txt)
    raw_lines = txt.splitlines()
    body: list[str] = []
    footnotes: list[tuple[str, str]] = []

    in_fn = False
    for ln in raw_lines:
        s = ln.strip()
        if not s:
            if not in_fn:
                body.append("")
            continue
        if _strip_running_header(s, running_keys):
            continue
        if re.match(r"^[-_*]{3,}$", s):
            in_fn = True
            continue
        m = _FOOTNOTE_LINE_RE.match(s)
        if m and (in_fn or (has_fn_rule and len(body) >= 4)):
            mk = m.group(1) or _norm_fn_symbol(m.group(2))
            fn_body = m.group(3).strip()
            # Avoid mistaking numbered headings or short list items early on page
            if mk in ("*", "**", "***", "†", "‡", "§") or in_fn or len(fn_body) >= 18:
                in_fn = True
                footnotes.append((mk, fn_body))
                continue
        if in_fn and footnotes:
            prev_mk, prev_txt = footnotes[-1]
            footnotes[-1] = (prev_mk, f"{prev_txt} {s}".strip())
        else:
            body.append(s)
    return body, footnotes


def _parse_html_table(html_str: str) -> TableBlock | None:
    headers: list[str] = []
    rows: list[list[str]] = []
    for tr_m in _HTML_TR_RE.finditer(html_str):
        cells = [
            re.sub(r"\s+", " ", _HTML_TAG_STRIP_RE.sub("", c_m.group(2))).strip()
            for c_m in _HTML_CELL_RE.finditer(tr_m.group(1))
        ]
        if not cells:
            continue
        is_hdr = bool(re.search(r"<th\b", tr_m.group(1), re.IGNORECASE)) and not headers and not rows
        if is_hdr:
            headers = cells
        else:
            rows.append(cells)
    if not headers and not rows:
        return None
    return TableBlock(headers=headers, rows=rows)


def _parse_markdown_blocks(lines: list[str], *, preserve_lines: bool = False) -> list[Block]:
    """Convert non-verse Markdown (including HTML <table>) lines into IR blocks."""
    blocks: list[Block] = []
    i = 0
    n = len(lines)
    while i < n:
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        # HTML <table>...</table> block emitted by MoganOCR-TR
        if re.match(r"^<table\b", s, re.IGNORECASE):
            tbl_parts = [s]
            i += 1
            while i < n and "</table>" not in tbl_parts[-1].lower():
                tbl_parts.append(lines[i].strip())
                i += 1
            tbl = _parse_html_table("\n".join(tbl_parts))
            if tbl is not None:
                blocks.append(tbl)
            continue
        hm = _MD_HEADING_RE.match(s)
        if hm:
            blocks.append(HeadingBlock(level=min(3, len(hm.group(1))), text=hm.group(2).strip()))
            i += 1
            continue
        # Markdown pipe table
        if "|" in s and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            headers = [c.strip() for c in s.strip("|").split("|")]
            rows: list[list[str]] = []
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            blocks.append(TableBlock(headers=headers, rows=rows))
            continue
        if preserve_lines:
            # Keep every individual line separate (critical for TOC pages!)
            blocks.append(ParagraphBlock(runs=_parse_inline_md(s), role="toc_entry"))
            i += 1
            continue
        # Paragraph accumulation until blank line / heading / table
        para_parts: list[str] = []
        while i < n:
            cur = lines[i].strip()
            if not cur or _MD_HEADING_RE.match(cur) or re.match(r"^<table\b", cur, re.IGNORECASE):
                break
            if "|" in cur and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]):
                break
            para_parts.append(cur)
            i += 1
        joined = " ".join(para_parts).strip()
        if joined:
            role = "quote" if joined.startswith(">") else "body"
            if role == "quote":
                joined = re.sub(r"^>\s*", "", joined)
            runs = _parse_inline_md(joined)
            if runs and all(r.italic for r in runs if r.text.strip()) and len(joined) < 160:
                role = "subtext"
            blocks.append(ParagraphBlock(runs=runs, role=role))
    return blocks


def _spans_to_runs(line: VisualLine) -> list[TextRun]:
    runs: list[TextRun] = []
    for sp in line.spans:
        txt = sp.text.replace("\x02", "").replace("\u00ad", "")
        if not txt:
            continue
        if (
            runs
            and runs[-1].italic == sp.italic
            and runs[-1].bold == sp.bold
            and runs[-1].sup == sp.sup
        ):
            runs[-1].text += txt
        else:
            runs.append(TextRun(text=txt, italic=sp.italic, bold=sp.bold, sup=sp.sup))
    return runs


def _dehyphenate_join(prev_runs: list[TextRun], next_runs: list[TextRun]) -> list[TextRun]:
    if not prev_runs:
        return list(next_runs)
    if not next_runs:
        return list(prev_runs)
    out = [TextRun(**asdict(r)) for r in prev_runs]
    last = out[-1]
    m = _TRAILING_HYPHEN_RE.search(last.text)
    if m:
        last.text = last.text[: m.start() + 1]
    elif not last.text.endswith(" "):
        last.text += " "
    for r in next_runs:
        if (
            out
            and out[-1].italic == r.italic
            and out[-1].bold == r.bold
            and out[-1].sup == r.sup
            and out[-1].footnote_ref == r.footnote_ref
            and out[-1].href == r.href
        ):
            out[-1].text += r.text
        else:
            out.append(TextRun(**asdict(r)))
    return out


def _line_height(vl: VisualLine) -> float:
    return max(1.0, vl.bbox[3] - vl.bbox[1])


def _extract_clean_digital_page(
    pg: PageGeom, running_keys: set[str], *, allow_verse: bool = True, preserve_lines: bool = False
) -> tuple[list[Block], list[tuple[str, list[TextRun]]]]:
    """Build blocks and footnotes directly from clean_digital PageGeom."""
    if len(pg.lines) == 1 and _BLANK_PLACEHOLDER_RE.match(pg.lines[0].text.strip()):
        return [], []
    body_lines: list[VisualLine] = []
    fn_lines: list[VisualLine] = []
    for vl in pg.lines:
        txt = vl.text.strip()
        if not txt:
            continue
        is_toc_row = preserve_lines and bool(_TOC_PAGE_NUM_RE.match(txt) or _TOC_SPACE_NUM_RE.match(txt))
        if not is_toc_row and _strip_running_header(txt, running_keys):
            continue
        # PDF Y increases upward: lines below footnote_rule_y have smaller Y
        if pg.footnote_rule_y > 0 and vl.bbox[3] <= pg.footnote_rule_y + 2.0:
            fn_lines.append(vl)
        else:
            body_lines.append(vl)

    # Parse footnotes below rule
    footnotes: list[tuple[str, list[TextRun]]] = []
    for fl in fn_lines:
        runs = _spans_to_runs(fl)
        if not runs:
            continue
        first_txt = runs[0].text.lstrip()
        m = _FOOTNOTE_LINE_RE.match(first_txt)
        m_sym = None if m else _FN_OCR_SYM_RE.match(first_txt)
        if m:
            mk = m.group(1) or _norm_fn_symbol(m.group(2))
            rest = m.group(3)
            new_runs = [TextRun(text=rest, italic=runs[0].italic, bold=runs[0].bold)] + runs[1:]
            footnotes.append((mk, new_runs))
        elif m_sym and not (
            set(m_sym.group(1)) <= {".", ","} and any(pmk.isdigit() for pmk, _ in footnotes)
        ):
            mk = _norm_fn_symbol(m_sym.group(1))
            rest = m_sym.group(2)
            new_runs = [TextRun(text=rest, italic=runs[0].italic, bold=runs[0].bold)] + runs[1:]
            footnotes.append((mk, new_runs))
        elif re.match(r"^(?:\d{1,3}[.)]?|\*{1,3}|[†‡§]|[•·]{1,3}|(?:,\.{1,2}){1,2}|\.{2,6})$", first_txt.strip()) and len(runs) > 1:
            raw_m = first_txt.strip().rstrip(".)")
            mk = raw_m if raw_m.isdigit() else _norm_fn_symbol(first_txt.strip())
            footnotes.append((mk, runs[1:]))
        elif footnotes:
            mk, prev_runs = footnotes[-1]
            footnotes[-1] = (mk, _dehyphenate_join(prev_runs, runs))
        else:
            footnotes.append(("", runs))  # Continuation from previous page

    blocks: list[Block] = []
    if not body_lines:
        return blocks, footnotes

    sizes = [_line_height(vl) for vl in body_lines]
    med_fs = median(sizes) if sizes else 10.0

    # TOC pages: keep every physical line separate so entries never merge into one paragraph
    if preserve_lines:
        for vl in body_lines:
            blocks.append(ParagraphBlock(runs=_spans_to_runs(vl), role="toc_entry"))
        return blocks, footnotes

    # Verse page: preserve every individual line & stanza gap (PDF Y increases upward)
    if allow_verse and pg.is_verse_page:
        steps = [body_lines[i].bbox[1] - body_lines[i + 1].bbox[1] for i in range(len(body_lines) - 1)]
        pos_steps = [s for s in steps if s > 2.0]
        med_step = median(pos_steps) if pos_steps else med_fs * 1.3
        cur_stanza: list[VerseLine] = []
        for idx, vl in enumerate(body_lines):
            if _line_height(vl) >= med_fs * 1.25 and vl.margin_counter is None:
                if cur_stanza:
                    blocks.append(StanzaBlock(lines=cur_stanza))
                    cur_stanza = []
                blocks.append(HeadingBlock(level=2, text=vl.text.strip()))
                continue
            cur_stanza.append(VerseLine(line_num=vl.margin_counter, runs=_spans_to_runs(vl)))
            if idx + 1 < len(body_lines) and steps[idx] > med_step * 1.35:
                blocks.append(StanzaBlock(lines=cur_stanza))
                cur_stanza = []
        if cur_stanza:
            blocks.append(StanzaBlock(lines=cur_stanza))
        return blocks, footnotes

    # Prose page: fold tall single-letter drop-caps into their first wrapped line
    xs = [vl.bbox[0] for vl in body_lines]
    left_margin = min(xs) if xs else 0.0
    drop_indices: set[int] = set()
    dc_wrapped: set[int] = set()
    merged_lines = list(body_lines)
    for i, vl in enumerate(merged_lines):
        t = vl.text.strip()
        if (
            1 <= len(t) <= 2
            and sum(c.isalpha() and c.isupper() for c in t) == 1
            and _line_height(vl) >= med_fs * 1.8
            and vl.bbox[0] <= left_margin + med_fs * 1.2
        ):
            dc_x1, dc_y0, dc_y1 = vl.bbox[2], vl.bbox[1], vl.bbox[3]
            adj = [
                j
                for j, o in enumerate(merged_lines)
                if j != i
                and _line_height(o) < med_fs * 1.35
                and o.bbox[0] >= dc_x1 - 4.0
                and o.bbox[1] >= dc_y0 - 4.0
                and o.bbox[3] <= dc_y1 + 6.0
            ]
            if adj:
                top_j = max(adj, key=lambda j: merged_lines[j].bbox[3])
                tgt = merged_lines[top_j]
                if tgt.spans:
                    sp0 = tgt.spans[0]
                    new_spans = (StyledSpan(t + sp0.text.lstrip(), sp0.italic, sp0.bold, sp0.sup),) + tgt.spans[1:]
                else:
                    new_spans = (StyledSpan(t + tgt.text.lstrip()),)
                merged_lines[top_j] = VisualLine(
                    (vl.bbox[0], tgt.bbox[1], tgt.bbox[2], tgt.bbox[3]),
                    t + tgt.text.lstrip(),
                    new_spans,
                    tgt.margin_counter,
                    tgt.gap_below,
                )
                drop_indices.add(i)
                dc_wrapped.update(adj)
    if drop_indices:
        kept = [(j, vl) for j, vl in enumerate(merged_lines) if j not in drop_indices]
        dc_wrapped = {new_i for new_i, (old_j, _) in enumerate(kept) if old_j in dc_wrapped}
        body_lines = [vl for _, vl in kept]

    # Prose page: detect headings, block-indented excerpts/epigraphs, paragraph indents, and vertical gaps
    steps = [body_lines[i].bbox[1] - body_lines[i + 1].bbox[1] for i in range(len(body_lines) - 1)]
    pos_steps = [s for s in steps if s > 2.0]
    med_step = median(pos_steps) if pos_steps else med_fs * 1.3
    body_xs = [vl.bbox[0] for vl in body_lines if _line_height(vl) >= med_fs * 0.90]
    body_left = min(body_xs) if body_xs else left_margin
    right_margin = max((vl.bbox[2] for vl in body_lines), default=pg.width * 0.9)

    def _is_indented_block_line(idx_i: int) -> bool:
        if idx_i in dc_wrapped:
            return False
        vl_i = body_lines[idx_i]
        return _line_height(vl_i) < med_fs * 1.22 and vl_i.bbox[0] >= body_left + med_fs * 1.4

    def _emit_indented_zone(start_i: int, end_i: int, is_epigraph: bool) -> None:
        zone = body_lines[start_i:end_i]
        q_x0 = min(vl.bbox[0] for vl in zone)
        q_runs: list[TextRun] = []
        a_runs: list[TextRun] = []
        in_attr = False
        q_role = "epigraph" if is_epigraph else "quote"
        a_role = "epigraph_attr" if is_epigraph else "quote"

        for k, vl_z in enumerate(zone):
            s_z = vl_z.text.strip()
            z_step = steps[start_i + k - 1] if k > 0 else 0.0
            prev_txt = "".join(r.text for r in q_runs).rstrip()
            starts_dash = bool(re.match(r"^[-–—]\s*\S", s_z))
            flush_right = vl_z.bbox[0] > q_x0 + med_fs * 1.0 and vl_z.bbox[2] >= right_margin - 12.0
            if not in_attr and (starts_dash or (k > 0 and flush_right and bool(re.search(r'[.!?…"”\'’]$', prev_txt)))):
                if q_runs:
                    blocks.append(ParagraphBlock(runs=q_runs, role=q_role))
                    q_runs = []
                in_attr = True
            if in_attr:
                if a_runs and (starts_dash or z_step > med_step * 1.45):
                    blocks.append(ParagraphBlock(runs=a_runs, role=a_role))
                    a_runs = []
                a_runs = _dehyphenate_join(a_runs, _spans_to_runs(vl_z))
            else:
                sub_indent = (
                    k > 0
                    and vl_z.bbox[0] > q_x0 + med_fs * 0.65
                    and k + 1 < len(zone)
                    and abs(zone[k + 1].bbox[0] - q_x0) <= med_fs * 0.65
                )
                if q_runs and (z_step > med_step * 1.45 or sub_indent):
                    blocks.append(ParagraphBlock(runs=q_runs, role=q_role))
                    q_runs = []
                q_runs = _dehyphenate_join(q_runs, _spans_to_runs(vl_z))
        if q_runs:
            blocks.append(ParagraphBlock(runs=q_runs, role=q_role))
        if a_runs:
            blocks.append(ParagraphBlock(runs=a_runs, role=a_role))

    def _is_body_para(runs: list[TextRun]) -> bool:
        t = "".join(r.text for r in runs).strip()
        return len(t) >= 75 or bool(re.search(r"[.!?…]$", t))

    cur_runs: list[TextRun] = []
    seen_body_para = False
    idx = 0
    while idx < len(body_lines):
        vl = body_lines[idx]
        if _line_height(vl) >= med_fs * 1.22:
            if cur_runs:
                if _is_body_para(cur_runs):
                    seen_body_para = True
                blocks.append(ParagraphBlock(runs=cur_runs))
                cur_runs = []
            lvl = 1 if _line_height(vl) >= med_fs * 1.45 else 2
            blocks.append(HeadingBlock(level=lvl, text=vl.text.strip()))
            idx += 1
            continue
        # Detect contiguous block-indented excerpt / epigraph zones (>= 2 lines)
        if _is_indented_block_line(idx):
            j = idx + 1
            while j < len(body_lines) and _is_indented_block_line(j) and steps[j - 1] <= med_step * 2.2:
                j += 1
            if j - idx >= 2:
                if cur_runs:
                    if _is_body_para(cur_runs):
                        seen_body_para = True
                    blocks.append(ParagraphBlock(runs=cur_runs))
                    cur_runs = []
                _emit_indented_zone(idx, j, is_epigraph=not seen_body_para)
                idx = j
                continue
        prev_gap = steps[idx - 1] if idx > 0 else 0.0
        same_col = idx > 0 and abs(vl.bbox[0] - body_lines[idx - 1].bbox[0]) <= 3.5 and prev_gap <= med_step * 1.25
        is_indent = idx not in dc_wrapped and not same_col and vl.bbox[0] > body_left + med_fs * 0.75
        new_para = cur_runs and (is_indent or prev_gap > med_step * 1.35)
        if new_para:
            if _is_body_para(cur_runs):
                seen_body_para = True
            blocks.append(ParagraphBlock(runs=cur_runs))
            cur_runs = []
        cur_runs = _dehyphenate_join(cur_runs, _spans_to_runs(vl))
        idx += 1
    if cur_runs:
        blocks.append(ParagraphBlock(runs=cur_runs))
    return blocks, footnotes


def _extract_ocr_page(
    pg: PageGeom, ocr_text: str, running_keys: set[str], *, allow_verse: bool = True, preserve_lines: bool = False
) -> tuple[list[Block], list[tuple[str, list[TextRun]]]]:
    """Combine MoganOCR-TR page text with PageGeom 2D layout."""
    body_lines, raw_fns = _split_ocr_body_and_footnotes(
        ocr_text, running_keys, has_fn_rule=pg.footnote_rule_y > 0
    )
    footnotes = [(mk, _parse_inline_md(txt)) for mk, txt in raw_fns]

    if allow_verse and pg.is_verse_page:
        # Keep non-heading, non-footnote, non-header visual lines for projection
        geom_body = [
            vl for vl in pg.lines
            if vl.text.strip()
            and not _strip_running_header(vl.text.strip(), running_keys)
            and (pg.footnote_rule_y <= 0 or vl.bbox[3] > pg.footnote_rule_y + 2.0)
        ]
        # Preserve leading headings emitted by OCR (markdown '#' or short heading matching top geom line)
        blocks: list[Block] = []
        verse_md_lines: list[str] = []
        med_fs = median([_line_height(vl) for vl in geom_body] or [10.0])
        top_geom_heading = (
            geom_body[0].text.strip()
            if geom_body and geom_body[0].margin_counter is None and (
                _line_height(geom_body[0]) >= med_fs * 1.15 or len(geom_body[0].text.strip()) <= 30
            )
            else ""
        )
        for ln in body_lines:
            s = ln.strip()
            hm = _MD_HEADING_RE.match(s)
            if hm:
                blocks.append(HeadingBlock(level=min(3, len(hm.group(1))), text=hm.group(2).strip()))
            elif not verse_md_lines and s and top_geom_heading and _word_sim(s, top_geom_heading) >= 0.72:
                blocks.append(HeadingBlock(level=2, text=s))
            else:
                verse_md_lines.append(ln)
        # Drop geom lines corresponding to headings at the top of the page
        if blocks and geom_body:
            heading_norms = {_norm_key(b.text) for b in blocks if isinstance(b, HeadingBlock)}
            geom_body = [
                vl for vl in geom_body
                if vl.margin_counter is not None
                or (_line_height(vl) < med_fs * 1.25 and _norm_key(vl.text) not in heading_norms)
            ]
        stanzas = project_ocr_to_verse_lines("\n".join(verse_md_lines), geom_body)
        blocks.extend(stanzas)
        return blocks, footnotes

    blocks = _parse_markdown_blocks(body_lines, preserve_lines=preserve_lines)
    return blocks, footnotes


def encode_raster_image(
    im: Image.Image,
    *,
    max_width: int | None = None,
    jpeg_quality: int = 82,
) -> tuple[bytes, str]:
    """Encode a raster image to the smallest e-reader-safe format (baseline JPEG or optimized PNG)."""
    if max_width is not None and im.width > max_width:
        new_h = max(1, int(round(im.height * (max_width / float(im.width)))))
        im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)

    if im.mode in ("RGBA", "LA") and im.getchannel("A").getextrema()[0] < 250:
        pbuf = io.BytesIO()
        im.save(pbuf, format="PNG", optimize=True)
        return pbuf.getvalue(), ".png"

    if im.mode in ("1", "L"):
        work = im.convert("L")
    else:
        rgb = im.convert("RGB")
        r, g, b = rgb.split()
        max_chroma = max(
            ImageChops.difference(r, g).getextrema()[1],
            ImageChops.difference(r, b).getextrema()[1],
            ImageChops.difference(g, b).getextrema()[1],
        )
        work = rgb.convert("L") if max_chroma <= 10 else rgb

    jbuf = io.BytesIO()
    work.save(jbuf, format="JPEG", quality=jpeg_quality, optimize=True, progressive=False)
    jbytes = jbuf.getvalue()

    # Only benchmark lossless PNG on flat / low-color digital graphics (avoids slow zlib on photos/scans)
    is_flat_graphic = work.getcolors(maxcolors=64) is not None
    if not is_flat_graphic and work.mode == "L":
        hist = work.histogram()
        is_flat_graphic = max(hist) >= 0.70 * (work.width * work.height)
    if is_flat_graphic:
        pbuf = io.BytesIO()
        work.save(pbuf, format="PNG", optimize=True)
        pbytes = pbuf.getvalue()
        if len(pbytes) <= len(jbytes) * 1.15:
            return pbytes, ".png"
    return jbytes, ".jpg"


def _render_figure_crop(
    pdf_or_path: Path | pdfium.PdfDocument,
    page_idx: int,
    bbox: tuple[float, float, float, float],
    out_path: Path,
    dpi: int = 150,
    tight_crop: bool = True,
) -> Path | None:
    """Render a figure bbox crop, tight-crop paper margins adaptively, reject blanks, and encode compactly."""
    owns_pdf = not isinstance(pdf_or_path, pdfium.PdfDocument)
    pdf = pdfium.PdfDocument(str(pdf_or_path)) if owns_pdf else pdf_or_path
    page = bmp = None
    try:
        page = pdf[page_idx]
        h_pt = float(page.get_height())
        scale = dpi / 72.0
        bmp = page.render(scale=scale)
        img = bmp.to_pil()
        x0 = max(0, int(bbox[0] * scale))
        y0 = max(0, int((h_pt - bbox[3]) * scale))
        x1 = min(img.width, int(bbox[2] * scale))
        y1 = min(img.height, int((h_pt - bbox[1]) * scale))
        if (x1 - x0) < 120 or (y1 - y0) < 90:
            return None
        crop = img.crop((x0, y0, x1, y1))
        gray = crop.convert("L")
        ext = gray.getextrema()
        if ext[1] - ext[0] < 25:
            return None
        if tight_crop:
            # Estimate paper luminance from 4% inset interior so scanner gutter shadows don't fake ink
            cw, ch = gray.size
            mx, my = max(1, int(cw * 0.04)), max(1, int(ch * 0.04))
            inner = gray.crop((mx, my, max(mx + 1, cw - mx), max(my + 1, ch - my)))
            hist = inner.histogram()
            tot = max(1, sum(hist))
            cum = 0
            p85 = 255
            for v, c in enumerate(hist):
                cum += c
                if cum >= 0.85 * tot:
                    p85 = v
                    break
            bg = max(180, p85)
            thr = max(100, min(230, bg - (25 if p85 >= 250 else 38)))
            in_mask = inner.point(lambda px: 255 if px < thr else 0)
            ink_box = in_mask.getbbox()
            if ink_box is None:
                return None
            ix0, iy0, ix1, iy1 = ink_box
            bw, bh = ix1 - ix0, iy1 - iy0
            if bw < 130 or bh < 95 or bw * bh < 25_000:
                return None
            ink_px = in_mask.crop(ink_box).histogram()[255]
            if ink_px / max(1, bw * bh) < 0.008:
                return None
            if ImageStat.Stat(inner.crop(ink_box)).stddev[0] < 9.0:
                return None
            # Preserve full-bleed edges when ink reaches inset boundary; otherwise pad tightly
            pad = 10
            fx0 = 0 if ix0 <= 2 else max(0, mx + ix0 - pad)
            fy0 = 0 if iy0 <= 2 else max(0, my + iy0 - pad)
            fx1 = cw if ix1 >= inner.width - 2 else min(cw, mx + ix1 + pad)
            fy1 = ch if iy1 >= inner.height - 2 else min(ch, my + iy1 + pad)
            crop = crop.crop((fx0, fy0, fx1, fy1))
        else:
            if crop.width < 150 or crop.height < 150 or crop.width * crop.height < 50_000:
                return None
        payload, suffix = encode_raster_image(crop, jpeg_quality=84)
        final_path = out_path.with_suffix(suffix)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        final_path.write_bytes(payload)
        return final_path
    finally:
        bmp = page = None  # type: ignore[assignment]
        if owns_pdf:
            pdf.close()
            gc.collect()


_TOC_LEADER_RE = re.compile(r"[\._\-·…]{3,}")
_TOC_INLINE_ENTRY_RE = re.compile(
    r"([A-ZÇĞİÖŞÜ][^\n]*?)\s+(?:[\._\-·…]{2,}\s*)?(\d{1,4}|[ivxlcdm]{1,7})(?=\s+[A-ZÇĞİÖŞÜ]|$)"
)
_ROMAN_PREFIX_RE = re.compile(r"^([IVXLCDM]+)\.\s*(.*)$")


_LOWER_OK_WORDS = frozenset(
    {"ve", "ile", "ya", "da", "de", "ki", "bir", "için", "of", "the", "and", "in", "to", "for", "on", "a", "an"}
)
_TOC_SMALL_WORDS = frozenset(
    {"ve", "veya", "ya", "da", "de", "ile", "ki", "mi", "mı", "mu", "mü", "of", "the", "and", "in", "to", "for", "on", "a", "an"}
)
_ROMAN_TOKEN_RE = re.compile(r"^[IVXLCDM]+$")
_VOWEL_CHARS = frozenset("AEIOUİIÖÜaeiouıiöüâîû")


def _tr_lower(s: str, is_tr: bool) -> str:
    if is_tr:
        s = s.replace("İ", "i").replace("I", "ı")
    return s.lower()


def _tr_cap(s: str, is_tr: bool) -> str:
    if not s:
        return s
    lo = _tr_lower(s, is_tr)
    first = "İ" if (is_tr and lo[0] == "i") else ("I" if (is_tr and lo[0] == "ı") else lo[0].upper())
    return first + lo[1:]


def _normalize_toc_title_case(title: str, lang: str = "tr") -> str:
    """Normalize irregular OCR mixed-case & ALL-CAPS small-caps TOC titles into consistent Title Case."""
    is_tr = lang.lower().startswith("tr")
    toks = title.split()
    alpha_toks = [t for t in toks if any(c.isalpha() for c in t) and not _ROMAN_TOKEN_RE.fullmatch(t.strip(".,:;!?"))]
    caps_toks = [t for t in alpha_toks if all(c.isupper() for c in t if c.isalpha()) and sum(c.isalpha() for c in t) >= 2]
    mostly_caps = len(alpha_toks) > 0 and len(caps_toks) >= len(alpha_toks) * 0.6

    out: list[str] = []
    after_sep = True
    for tok in toks:
        if tok in ("-", "–", "—", ":", "/") or re.fullmatch(r"\d+\.?", tok):
            out.append(tok)
            after_sep = True
            continue
        bare = tok.strip(".,:;!?()\"“”'’")
        if _ROMAN_TOKEN_RE.fullmatch(bare) and len(bare) <= 6:
            out.append(tok)
            after_sep = tok.endswith((".", ":", "—", "-"))
            continue
        letters = [c for c in bare if c.isalpha()]
        if not letters:
            out.append(tok)
            after_sep = tok.endswith((":", "—", "-"))
            continue
        is_all_caps = len(letters) >= 2 and all(c.isupper() for c in letters)
        lo_bare = _tr_lower(bare, is_tr)
        # Preserve genuine short acronyms (vowel-less like TBMM/PDF, or <=3 letters like DNA/ABD in Title Case lines)
        if is_all_caps and (
            (2 <= len(letters) <= 5 and not any(c in _VOWEL_CHARS for c in letters))
            or (not mostly_caps and len(letters) <= 3 and lo_bare not in _TOC_SMALL_WORDS and lo_bare not in ("bir", "eki", "not", "son"))
        ):
            out.append(tok)
            after_sep = tok.endswith((":", "—", "-"))
            continue

        has_irreg = bool(re.search(r"[A-ZÇĞİÖŞÜ]{2,}['’][a-zçğıöşü]+", tok))
        if not has_irreg:
            for seg in re.split(r"['’\-:/]+", tok):
                sl = [c for c in seg if c.isalpha()]
                if len(sl) >= 2 and any(sl[k].islower() and sl[k + 1].isupper() for k in range(len(sl) - 1)):
                    has_irreg = True
                    break
                if len(sl) >= 3 and sl[0].isupper() and sl[1].isupper() and any(c.islower() for c in sl[2:]):
                    has_irreg = True
                    break

        if is_all_caps or has_irreg:
            parts = re.split(r"(['’\-])", tok)
            rebuilt: list[str] = []
            for pi, p in enumerate(parts):
                if p in ("'", "’", "-"):
                    rebuilt.append(p)
                elif pi > 0 and parts[pi - 1] in ("'", "’"):
                    rebuilt.append(_tr_lower(p, is_tr))
                elif pi == 0:
                    lo = _tr_lower(p, is_tr)
                    rebuilt.append(lo if (not after_sep and lo in _TOC_SMALL_WORDS) else _tr_cap(p, is_tr))
                else:
                    rebuilt.append(_tr_cap(p, is_tr))
            new_tok = "".join(rebuilt)
        else:
            new_tok = tok
        out.append(new_tok)
        after_sep = new_tok.endswith((":", "—", "-", "."))
    return " ".join(out)


def _clean_toc_title(raw: str) -> str:
    s = _TOC_LEADER_RE.sub(" ", raw)
    s = re.sub(r"\s+", " ", s).strip(" ._-·…")
    # Merge OCR-split leading multi-digit chapter numbers (e.g. '1 3 BÜYÜK' -> '13 BÜYÜK')
    s = re.sub(r"^(\d)\s+(\d)\s+(\d)(?=\s+\S)", r"\1\2\3", s)
    s = re.sub(r"^(\d)\s+(\d)(?=\s+\S)", r"\1\2", s)
    s = re.sub(r"\s+([:;,])", r"\1", s)
    return s


def _parse_toc_entries_from_blocks(blocks: list[Block]) -> list[tuple[str, str]]:
    """Extract (title, page_label) pairs from TOC section blocks (tables, lines, wrapped, or inline OCR)."""
    rows: list[tuple[str, str]] = []
    pending_title = ""
    for blk in blocks:
        if isinstance(blk, TableBlock):
            pending_title = ""
            for r in blk.rows:
                if len(r) >= 2 and _clean_toc_title(r[0]):
                    rows.append((_clean_toc_title(r[0]), r[-1].strip()))
        elif isinstance(blk, ParagraphBlock):
            txt = "".join(r.text for r in blk.runs).strip()
            for ln in txt.splitlines():
                s = re.sub(r"\s+", " ", ln).strip()
                if not s or _norm_key(s) in ("icindekiler", "contents"):
                    continue
                # If OCR merged multiple TOC rows onto one very long line, split per entry
                if len(s) > 130:
                    hits = _TOC_INLINE_ENTRY_RE.findall(s)
                    if len(hits) >= 2:
                        pending_title = ""
                        for t, pg_lbl in hits:
                            ct = _clean_toc_title(t)
                            if len(ct) >= 2:
                                rows.append((ct, pg_lbl.strip()))
                        continue
                m = _TOC_PAGE_NUM_RE.match(s) or _TOC_SPACE_NUM_RE.match(s)
                if m:
                    head_m = m.group(1).strip()
                    # Don't glue a standalone part/group heading (e.g. 'The TROJAN EPIC') onto a numbered chapter row
                    if pending_title and re.match(r"^(?:\d{1,3}(?:\.|\s)|(?:Book|Chapter|Bölüm|Kitap|Ek|Appendix)\b)", head_m, re.I):
                        pending_title = ""
                    ct = _clean_toc_title(f"{pending_title} {head_m}" if pending_title else head_m)
                    pending_title = ""
                    if len(ct) >= 2:
                        rows.append((ct, m.group(2).strip()))
                elif (lm := _TOC_LEADER_RE.search(s)):
                    head = s[: lm.start()]
                    tail = s[lm.end() :].strip()
                    ct = _clean_toc_title(f"{pending_title} {head}" if pending_title else head)
                    pending_title = ""
                    pg_lbl = tail if re.fullmatch(r"(?:\d{1,4}|[ivxlcdmIVXLCDM]{1,7})", tail) else ""
                    if len(ct) >= 2:
                        rows.append((ct, pg_lbl))
                elif len(s) <= 85 and not re.match(r"^(?:[IVXLCDM]+\.\s*KISIM|BÖLÜM|KISIM|PART)\b", s, re.IGNORECASE):
                    pending_title = f"{pending_title} {s}".strip() if pending_title else s
                else:
                    pending_title = ""
    return rows


def _title_noise_score(title_s: str) -> int:
    """Score OCR-like title defects: stray letters/digits, mid-word case jumps, unexpected lowercase."""
    toks = title_s.split()
    noise = 0
    for idx_t, tok in enumerate(toks):
        if idx_t > 0 and tok.isdigit():
            noise += 4
            continue
        letters = [c for c in tok if c.isalpha()]
        if len(letters) == 1 and tok.lower() not in ("a", "o", "i", "v", "x"):
            noise += 3
        # Check intra-word uppercase after lowercase within alphabetic runs (excluding apostrophe suffixes)
        for seg in re.split(r"['’\-:/]+", tok):
            sl = [c for c in seg if c.isalpha()]
            if len(sl) >= 2 and any(sl[k].islower() and sl[k + 1].isupper() for k in range(len(sl) - 1)):
                noise += 3
            elif len(sl) >= 3 and sl[0].isupper() and sl[1].isupper() and any(c.islower() for c in sl[2:]):
                noise += 3
        if idx_t > 0 or not tok.isdigit():
            if letters and letters[0].islower() and tok.lower() not in _LOWER_OK_WORDS:
                noise += 1
    return noise


def _infer_openings_from_toc(
    toc_rows: list[tuple[str, str]],
    geoms: dict[int, PageGeom],
    toc_page_set: set[int],
    page_count: int,
) -> dict[int, tuple[str, int, str]]:
    """Calibrate printed-page -> PDF-page offset from TOC entries and synthesize chapter openings."""
    arabic_rows: list[tuple[str, int]] = []
    for title_s, plbl in toc_rows:
        if plbl.isdigit():
            pnum = int(plbl)
            if 1 <= pnum <= page_count + 50:
                arabic_rows.append((title_s, pnum))
    if len(arabic_rows) < 3:
        return {}

    # Vote on offset delta = pdf_idx - printed_page by matching TOC titles against page top lines
    from collections import Counter

    votes: Counter[int] = Counter()
    probe = arabic_rows[:12] + arabic_rows[len(arabic_rows) // 2 : len(arabic_rows) // 2 + 6]
    max_toc_p = max(toc_page_set) if toc_page_set else 0
    for title_s, pnum in probe:
        # Strip 'I. Bölüm:' or leading chapter number prefix for flexible top-line matching
        t_clean = re.sub(
            r"^(?:[IVXLCDM0-9]+\.\s*(?:Bölüm|Kitap|Kısım|Chapter)?[:.\s-]*|\d{1,3}\s+)",
            "",
            title_s,
            flags=re.IGNORECASE,
        ).strip() or title_s
        for delta in range(-15, 60):
            cand_p = pnum + delta
            if cand_p <= max_toc_p or cand_p not in geoms:
                continue
            pg = geoms[cand_p]
            if not pg.lines:
                continue
            top_txt = " ".join(vl.text.strip() for vl in pg.lines[:3])
            if _word_sim(title_s, top_txt) >= 0.58 or _word_sim(t_clean, top_txt) >= 0.62:
                votes[delta] += 1
                break
    if not votes:
        return {}
    best_delta, best_cnt = votes.most_common(1)[0]
    if best_cnt < 2:
        return {}

    resolved: list[tuple[str, int | None]] = []
    out: dict[int, tuple[str, int, str]] = {}
    for title_s, plbl in toc_rows:
        pdf_p = (int(plbl) + best_delta) if plbl.isdigit() else None
        if pdf_p is not None and max_toc_p < pdf_p < page_count and pdf_p in geoms:
            out.setdefault(pdf_p, (title_s, 1, "chapter"))
            resolved.append((title_s, pdf_p))
        else:
            resolved.append((title_s, None))

    # Recover TOC rows with garbled/missing page numbers by scanning between resolved neighbors
    for idx_r, (title_s, pdf_p) in enumerate(resolved):
        if pdf_p is not None:
            continue
        prev_p = next((p for _, p in reversed(resolved[:idx_r]) if p is not None), None)
        next_p = next((p for _, p in resolved[idx_r + 1 :] if p is not None), None)
        if prev_p is None:
            continue
        hi_p = next_p if next_p is not None else min(page_count, prev_p + 45)
        if hi_p - prev_p < 2 or hi_p - prev_p > 80:
            continue
        t_clean = re.sub(
            r"^(?:[IVXLCDM0-9]+\.\s*(?:Bölüm|Kitap|Kısım|Chapter)?[:.\s-]*|\d{1,3}\s+)",
            "",
            title_s,
            flags=re.IGNORECASE,
        ).strip() or title_s
        best_p, best_sc = None, 0.0
        for cand_p in range(prev_p + 1, hi_p):
            pg = geoms.get(cand_p)
            if not pg or len(pg.lines) < 3:
                continue
            top_lines = [vl.text.strip() for vl in pg.lines[:3] if len(vl.text.strip()) <= 85]
            cands = top_lines + ([" ".join(top_lines[:2])] if len(top_lines) >= 2 else [])
            sc = max((max(_word_sim(title_s, c), _word_sim(t_clean, c)) for c in cands), default=0.0)
            if sc > best_sc:
                best_sc, best_p = sc, cand_p
        if best_p is not None and best_sc >= 0.65:
            out.setdefault(best_p, (title_s, 1, "chapter"))
    return out


def _should_merge_prose(prev_blk: ParagraphBlock, next_blk: ParagraphBlock) -> bool:
    if prev_blk.role != "body" or next_blk.role != "body":
        return False
    prev_txt = "".join(r.text for r in prev_blk.runs).rstrip()
    next_txt = "".join(r.text for r in next_blk.runs).lstrip()
    if not prev_txt or not next_txt:
        return False
    if _SENTENCE_END_RE.search(prev_txt):
        return False
    return next_txt[0].islower() or prev_txt.endswith("-")


def assemble_book_ir(
    pdf_path: Path,
    work_dir: Path,
    *,
    page_indices: list[int] | None = None,
    ocr_texts: dict[int, str] | None = None,
    profile: BookLayoutProfile | None = None,
    geoms: dict[int, PageGeom] | None = None,
    title: str | None = None,
    author: str | None = None,
    language: str = "tr",
    cover_page: int | None = None,
    no_cover: bool = False,
    on_progress: object | None = None,
) -> BookIR:
    """Assemble a complete BookIR from PageGeom + either clean_digital or MoganOCR-TR outputs."""
    pdf_path = Path(pdf_path)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    if profile is None:
        profile = extract_book_layout(pdf_path)
    if geoms is None:
        geoms = extract_page_geoms(pdf_path, page_indices=page_indices, profile=profile)

    ordered_pages = sorted(geoms.keys())
    running_keys = {_norm_key(k) for k in profile.running_header_keys if k}

    # Dedicated book cover extraction (decoupled from interior figure extraction)
    cover_image, cover_page_idx = extract_book_cover(
        pdf_path, work_dir, cover_page=cover_page, no_cover=no_cover
    )
    figures: list[str] = [cover_image] if cover_image else []
    img_dir = work_dir / "images"
    fig_pdf = pdfium.PdfDocument(str(pdf_path))
    try:

        # Map chapter openings and part dividers for section boundaries
        openings_by_page: dict[int, tuple[str, int, str]] = {}
        is_tr_lang = language.lower().startswith("tr")
        for p in profile.part_divider_pages:
            part_txt = " ".join(vl.text.strip() for vl in geoms[p].lines[:2]).strip() if p in geoms else ""
            if _BLANK_PLACEHOLDER_RE.match(part_txt):
                continue
            fallback_part = f"Bölüm {p}" if is_tr_lang else f"Part {p}"
            part_title = _normalize_toc_title_case(part_txt, language) if part_txt else fallback_part
            openings_by_page[p] = (part_title, 1, "part")
        for op in profile.chapter_openings:
            title_s = (" ".join(op.heading_lines) or f"Bölüm {op.page_index}").strip()
            openings_by_page[op.page_index] = (
                title_s,
                1 if op.page_index in profile.part_divider_pages else 2,
                "chapter",
            )

        toc_page_set = set(profile.toc_pages)

        # Pre-parse printed TOC pages so TOC page numbers can fill in missing chapter openings
        pre_toc_rows: list[tuple[str, str]] = []
        for tp_idx in sorted(toc_page_set):
            if tp_idx not in geoms:
                continue
            pg_t = geoms[tp_idx]
            if ocr_texts is not None and tp_idx in ocr_texts:
                t_blks, _ = _extract_ocr_page(pg_t, ocr_texts[tp_idx], running_keys, allow_verse=False, preserve_lines=True)
            else:
                t_blks, _ = _extract_clean_digital_page(pg_t, running_keys, allow_verse=False, preserve_lines=True)
            pre_toc_rows.extend(_parse_toc_entries_from_blocks(t_blks))

        if len(pre_toc_rows) >= 3:
            toc_openings = _infer_openings_from_toc(pre_toc_rows, geoms, toc_page_set, profile.page_count)
            for op_p, op_val in toc_openings.items():
                openings_by_page.setdefault(op_p, op_val)

        sections: list[Section] = []
        toc_raw_rows: list[tuple[str, str]] = []
        cur_sec: Section | None = None
        sec_counter = 0

        def _start_section(sec_title: str, level: int, kind: str) -> Section:
            nonlocal sec_counter, cur_sec
            sec_counter += 1
            sid = f"sec-{sec_counter:03d}"
            cur_sec = Section(id=sid, title=sec_title, level=level, kind=kind)
            sections.append(cur_sec)
            return cur_sec

        for p_idx in ordered_pages:
            if on_progress is not None:
                on_progress(1)  # type: ignore[operator]
            if cover_page_idx is not None and p_idx == cover_page_idx:
                continue
            pg = geoms[p_idx]
            is_toc_pg = p_idx in toc_page_set
            allow_v = (p_idx > profile.imprint_end_page) and (not is_toc_pg)
            if ocr_texts is not None and p_idx in ocr_texts:
                page_blocks, page_raw_fns = _extract_ocr_page(
                    pg, ocr_texts[p_idx], running_keys, allow_verse=allow_v, preserve_lines=is_toc_pg
                )
            else:
                page_blocks, page_raw_fns = _extract_clean_digital_page(
                    pg, running_keys, allow_verse=allow_v, preserve_lines=is_toc_pg
                )

            # Render surviving non-decorative figures (skip TOC pages; place top-band figures above captions)
            if not is_toc_pg:
                top_figs: list[Block] = []
                bot_figs: list[Block] = []
                top_text_y = max((vl.bbox[3] for vl in pg.lines), default=0.0)
                for fi, fbox in enumerate(pg.figures):
                    saved = _render_figure_crop(
                        fig_pdf, p_idx, fbox.bbox, img_dir / f"p{p_idx:04d}_fig{fi}.img", tight_crop=True
                    )
                    if saved is not None:
                        rel = f"images/{saved.name}"
                        figures.append(rel)
                        fblk = FigureBlock(src=rel, alt=f"Şekil {len(figures)}")
                        if top_text_y > 0 and fbox.bbox[1] >= top_text_y - 6.0:
                            top_figs.append(fblk)
                        else:
                            bot_figs.append(fblk)
                if top_figs:
                    page_blocks = top_figs + page_blocks
                if bot_figs:
                    page_blocks.extend(bot_figs)

            if not page_blocks and not page_raw_fns:
                continue

            # Decide section boundary
            if p_idx in toc_page_set:
                if cur_sec is None or cur_sec.kind != "toc":
                    toc_heading = "İçindekiler" if is_tr_lang else "Contents"
                    if page_blocks and isinstance(page_blocks[0], ParagraphBlock):
                        h0_t = "".join(r.text for r in page_blocks[0].runs).strip()
                        if _norm_key(h0_t) in ("icindekiler", "contents", "tableofcontents"):
                            toc_heading = h0_t
                    _start_section(toc_heading, 1, "toc")
                toc_raw_rows.extend(_parse_toc_entries_from_blocks(page_blocks))
            elif p_idx in openings_by_page:
                op_title, op_lvl, op_kind = openings_by_page[p_idx]
                # Consume leading division label (heading or short paragraph) + title headings so they aren't duplicated
                if page_blocks and (
                    isinstance(page_blocks[0], HeadingBlock)
                    or (
                        isinstance(page_blocks[0], ParagraphBlock)
                        and _DIVISION_LABEL_RE.match("".join(r.text for r in page_blocks[0].runs).strip())
                    )
                ):
                    h0 = (
                        page_blocks[0].text.strip()
                        if isinstance(page_blocks[0], HeadingBlock)
                        else "".join(r.text for r in page_blocks[0].runs).strip()
                    )
                    page_blocks = page_blocks[1:]
                    sub_parts: list[str] = []
                    if _DIVISION_LABEL_RE.match(h0):
                        while page_blocks and isinstance(page_blocks[0], HeadingBlock) and len(sub_parts) < 4:
                            sub_parts.append(page_blocks[0].text.strip())
                            page_blocks = page_blocks[1:]
                    if sub_parts:
                        op_title = f"{h0} - {' '.join(sub_parts)}"
                    elif h0 and (not op_title or op_title.startswith("Bölüm ")):
                        op_title = h0
                    # If leading heading was a bare chapter number / appendix label (e.g. '1', '5', '___ 14', 'Ek I'),
                    # also consume an immediately following title line matching op_title
                    if len(re.sub(r"[_\-\s.]+", "", h0)) <= 6 and page_blocks and isinstance(page_blocks[0], (HeadingBlock, ParagraphBlock)):
                        nxt_t = (
                            page_blocks[0].text.strip()
                            if isinstance(page_blocks[0], HeadingBlock)
                            else "".join(r.text for r in page_blocks[0].runs).strip()
                        )
                        pref_m = re.match(r"^((?:Ek\s+[IVXLCDM]+|\d{1,3}(?:\s+\d)?)\s+)(.+)$", op_title, re.I)
                        op_pref = pref_m.group(1) if pref_m else ""
                        op_body = pref_m.group(2) if pref_m else op_title
                        if 2 <= len(nxt_t) <= 85 and max(_word_sim(nxt_t, op_title), _word_sim(nxt_t, op_body)) >= 0.65:
                            nxt_clean = re.sub(r"\s+([:;,])", r"\1", nxt_t)
                            if len(nxt_clean.split()) <= len(op_body.split()) and _title_noise_score(nxt_clean) < _title_noise_score(op_body):
                                op_title = f"{re.sub(r'\s+', ' ', op_pref.strip())} {nxt_clean}".strip() if op_pref else nxt_clean
                            page_blocks = page_blocks[1:]
                elif page_blocks and isinstance(page_blocks[0], ParagraphBlock):
                    p0_t = "".join(r.text for r in page_blocks[0].runs).strip()
                    pref_m = re.match(r"^((?:Ek\s+[IVXLCDM]+|\d{1,3}(?:\s+\d)?)\s+)(.+)$", op_title, re.I)
                    op_pref = pref_m.group(1) if pref_m else ""
                    op_body = pref_m.group(2) if pref_m else op_title
                    if 2 <= len(p0_t) <= 85 and max(_word_sim(p0_t, op_title), _word_sim(p0_t, op_body)) >= 0.65:
                        p0_clean = re.sub(r"\s+([:;,])", r"\1", p0_t)
                        if len(p0_clean.split()) <= len(op_body.split()) and _title_noise_score(p0_clean) < _title_noise_score(op_body):
                            op_title = f"{re.sub(r'\s+', ' ', op_pref.strip())} {p0_clean}".strip() if op_pref else p0_clean
                        page_blocks = page_blocks[1:]
                _start_section(op_title, op_lvl, op_kind)
            elif cur_sec is None:
                first_title = pdf_path.stem
                if page_blocks and isinstance(page_blocks[0], HeadingBlock):
                    first_title = page_blocks[0].text.strip() or first_title
                    page_blocks = page_blocks[1:]
                kind = "frontmatter" if p_idx <= profile.imprint_end_page else "chapter"
                _start_section(first_title, 1, kind)
            elif cur_sec.kind == "toc":
                # Left TOC pages -> start body/frontmatter section
                nxt_title = "Giriş" if is_tr_lang else "Introduction"
                if page_blocks and isinstance(page_blocks[0], HeadingBlock):
                    nxt_title = page_blocks[0].text.strip() or nxt_title
                    page_blocks = page_blocks[1:]
                _start_section(nxt_title, 1, "chapter")

            assert cur_sec is not None

            # Assign chapter-scoped sequential footnote IDs, merge false-split continuations, and repair OCR glitches
            page_fn_defs = _normalize_page_footnotes(cur_sec.footnotes, page_raw_fns, sec_counter)

            # Link footnote callouts with monotonic tiered DP alignment
            if page_fn_defs:
                page_blocks = recover_footnote_callouts(page_blocks, page_fn_defs, pg.sup_anchors)

            # Rejoin prose paragraphs split across page turns (NEVER merge StanzaBlock)
            if (
                cur_sec.blocks
                and page_blocks
                and isinstance(cur_sec.blocks[-1], ParagraphBlock)
                and isinstance(page_blocks[0], ParagraphBlock)
                and _should_merge_prose(cur_sec.blocks[-1], page_blocks[0])
            ):
                cur_sec.blocks[-1].runs = _dehyphenate_join(cur_sec.blocks[-1].runs, page_blocks[0].runs)
                page_blocks = page_blocks[1:]

            cur_sec.blocks.extend(page_blocks)
    finally:
        fig_pdf.close()
        gc.collect()

    # Build clickable BookIR.toc aligned 1-to-1 to real section IDs (with Roman prefix & completeness fallback)
    toc_entries: list[TocEntry] = []
    body_sections = [s for s in sections if s.kind not in ("toc", "frontmatter")]
    sec_by_norm = {_norm_key(s.title): s for s in body_sections}
    used_sec_ids: set[str] = set()
    if toc_raw_rows:
        for raw_title, page_lbl in toc_raw_rows:
            nk = _norm_key(raw_title)
            matched = sec_by_norm.get(nk)
            if matched is not None and matched.id in used_sec_ids:
                matched = None
            rm_toc = _ROMAN_PREFIX_RE.match(raw_title)
            toc_roman = rm_toc.group(1) if rm_toc else None
            toc_sub = rm_toc.group(2).strip() if rm_toc else raw_title
            toc_bare = re.sub(r"^(?:(?:book|chapter|bölüm|kitap|kısım)\s+)?\d{1,3}\.?\s+", "", toc_sub, flags=re.I).strip()
            if matched is None:
                best_sc, best_s = 0.0, None
                for s in body_sections:
                    if s.id in used_sec_ids:
                        continue
                    sec_bare = re.sub(r"^(?:(?:book|chapter|bölüm|kitap|kısım)\s+)?\d{1,3}\.?\s+", "", s.title, flags=re.I).strip()
                    sc = max(
                        _word_sim(raw_title, s.title),
                        _word_sim(toc_sub, s.title),
                        _word_sim(toc_bare, sec_bare) if (toc_bare and sec_bare) else 0.0,
                    )
                    rm_sec = _ROMAN_PREFIX_RE.match(s.title)
                    if toc_roman and rm_sec and rm_sec.group(1) == toc_roman:
                        sc = max(sc, 0.92)
                    if sc > best_sc:
                        best_sc, best_s = sc, s
                if best_s is not None and best_sc >= 0.72:
                    matched = best_s
            if matched is not None:
                used_sec_ids.add(matched.id)
                raw_noise = _title_noise_score(raw_title)
                sec_noise = _title_noise_score(matched.title)
                # Upgrade terse/noisy section title only if TOC title is at least as clean
                if len(raw_title) > len(matched.title) and matched.kind == "chapter" and raw_noise <= sec_noise:
                    matched.title = raw_title
                display_title = matched.title if sec_noise < raw_noise else raw_title
                display_title = re.sub(r"^(\d{1,3})\s+(?!\d)", r"\1. ", display_title)
                display_title = re.sub(
                    r"^((?:Ek|Appendix|Book|Chapter)\s+[IVXLCDM\d]+)\s+(?![-–—:])",
                    r"\1 — ",
                    display_title,
                    flags=re.I,
                )
                display_title = _normalize_toc_title_case(display_title, language)
                if matched.kind == "chapter":
                    matched.title = display_title
                toc_entries.append(
                    TocEntry(
                        title=display_title,
                        level=matched.level,
                        section_id=matched.id,
                        page_label=page_lbl,
                    )
                )
    # Guarantee TOC never drops the majority of real book sections
    content_secs = [s for s in body_sections if s.kind != "frontmatter"]
    if not toc_entries or (len(content_secs) >= 4 and len(toc_entries) < len(content_secs) // 2):
        toc_entries = [
            TocEntry(title=_normalize_toc_title_case(s.title, language), level=s.level, section_id=s.id)
            for s in body_sections
        ]

    # Ensure multi-section books always have a clickable TOC page in the spine
    if len(toc_entries) >= 2 and not any(s.kind == "toc" for s in sections):
        insert_at = next((i for i, s in enumerate(sections) if s.kind != "frontmatter"), 0)
        toc_lbl = "İçindekiler" if is_tr_lang else "Contents"
        sections.insert(insert_at, Section(id="sec-toc", title=toc_lbl, level=1, kind="toc"))

    book_title = (title or pdf_path.stem).strip()
    metadata = BookMetadata(
        title=book_title,
        author=(author or "").strip(),
        language=language,
        cover_image=cover_image,
    )
    return BookIR(
        schema_version=SCHEMA_VERSION,
        metadata=metadata,
        toc=toc_entries,
        sections=sections,
        figures=figures,
    )
# @end PDF-IR-MODEL
