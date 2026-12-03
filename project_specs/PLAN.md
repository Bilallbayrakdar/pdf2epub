# Unified Publisher/Classical-Edition PDF Layout & ClearScan Repair Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace scattered, book-specific Markdown regex workarounds with a single 2D PDF layout & typesetting analyzer (`[PDF-MD-LAYOUT]`) and an adaptive ClearScan visual-line reconciler (`[PDF-MD-GLYPH]`) so all books sharing classical/publisher print conventions (*İlyada*, *Odysseia*, *Argonautika*, *Troya*, *Kahramanlar*, and unseen future editions) convert with clean text, split chapters/parts, linked multi-page TOCs, stripped running headers, EPUB 3 footnotes, and continuous 5-line verse counters on the first try.

**Architecture:** Four sequential tasks across `[PDF-MD]` and `[MD-EPUB]`: (1) create `modules/pdf_layout.py` (`[PDF-MD-LAYOUT]`) to extract a cached `BookLayoutProfile` (running headers, imprint bounds, TOC rows, non-figure half-title part dividers, chapter-opening sinkage, left/right margin verse counters, and bottom-rule footnote zones) and wire `modules/structure_norm.py` to consume it; (2) upgrade `modules/glyph_repair.py` (`[PDF-MD-GLYPH]`) and `modules/pdf2md.py` (`[PDF-MD-CONV]`) with a 32-line ClearScan corruption probe, single-render NumPy-sliced `PP-OCRv5` ONNX + Surya recognition, and token-level `(PDF, OCR)` reconciliation that heals dropped letters while preserving superscript callouts and Turkish diacritics; (3) refactor `modules/contents_toc.py`, `modules/verse_lineno.py`, and `modules/mark2epub.py` (`[MD-EPUB-TOC]`, `[MD-EPUB-VERSE]`, `[MD-EPUB-CHAP]`) to remove hardcoded work titles (`"odysseia"`), heal multi-table TOC Roman sequences, support standalone `# I. Bölüm` chapters without letting prose-essay summaries steal anchors, and split/align left- and right-margin verse counters across all books; and (4) update `anchor_map/anchors.jsonl`, heal & rebuild `İlyada.md` + `İlyada.epub`, regression-verify all 5 books, and run the `16/16` `SPEC.md` verification suite.

**Tech Stack:** Python 3.13 (`.venv`), `pypdfium2`, `onnxruntime` (`PP-OCRv5`), `surya-ocr`, `numpy`, `Pillow`, `python-markdown`, `regex`, `lxml`.

**Spec:**
- `project_specs/pdf_md/SPEC.md` (`[PDF-MD-LAYOUT]`, `[PDF-MD-GLYPH]`, `[PDF-MD-FOOT]`, `[PDF-MD-CONV]`)
- `project_specs/md_epub/SPEC.md` (`[MD-EPUB-TOC]`, `[MD-EPUB-HEAD]`, `[MD-EPUB-VERSE]`, `[MD-EPUB-CHAP]`)

## Global Constraints

- Always activate `.venv` before running Python (`. .venv/bin/activate && python ...`); `pytest` and `mcp` are not installed in `.venv` — run deterministic inline `python -c "..."` checks and `ruff check --select E9,F`.
- Zero new third-party dependencies (`requirements.txt` unchanged).
- Zero hardcoded book, author, or series title literals in production code (`modules/`, `main.py`).
- Release `pypdfium2` `page` and `textpage` handles per loop iteration before `pdf.close()`, and clamp ONNX/PyTorch threads to cgroup CPU quota (`_effective_cpus()`).
- All Markdown transformations (`normalize_footnotes_and_breaks`, `link_contents`, `normalize_heading_hierarchy`, `format_verse_line_numbers`, `unwrap_verse_counter_tables`) must remain strictly idempotent and work both with `pdf_path` and in Markdown-only (`pdf_path=None`) mode.
- Remove any temporary test/scratch files immediately after verification; never stage or commit anything under `data/`.
- Every generated `.epub` must pass `xhtml_gate` (`0` XML/XHTML errors) and `verify_no_prose_duplication`.

## Review Focus

1. **Full-page map/illustration labels (`MISIR`, `FRİGYA` in *Troya*/*Kahramanlar*) vs. true half-title Part dividers (`İLYADA`, `ODYSSEİA`, `ARGONAUTİKA`, `PERSEUS`):** A figure page with 1–2 map labels must never be classified as a `part_divider`. Pin in Task 1 by computing page image object coverage (`image_area > 0.35 * W * H`) and asserting map pages are excluded from `part_divider_keys`.
2. **Prose-essay chapter summaries (`# I. Bölüm (Alpha)...` on continuation pages of *İlyada* / *Odysseia*) vs. true poem chapter openings (`# I. Bölüm` at p. 88) and trailing running headers (`#### XXIV. Bölüm` at p. 656):** Summary headings inside introductory essays must never steal `I.–XXIV. Bölüm` chapter anchors, and trailing `#### XXIV. Bölüm` running headers must never create a duplicate 25th chapter. Pin in Task 3 by gating `<Roman>. Bölüm|Kitap` body targets against `BookLayoutProfile.chapter_openings` / post-Part-divider position and requiring `lvl <= 2` or unique non-repeating position.
3. **OCR diacritic/superscript loss during ClearScan line reconciliation (`İonya'da -> Ionya'da`, `artık -> artk`, `gönderdi.19 -> gönderdi.`):** Blindly replacing PDF text with `PP-OCRv5` output would strip Turkish `İ`/`ı` dots or superscript footnote callouts where the PDF text layer was already right. Pin in Task 2 via `reconcile_visual_line` unit assertions verifying `Akhilleus'un öfkesini` is healed from OCR while `İonya'da` and superscript `19` are preserved from the PDF.
4. **`\ufffe` / `\x02` soft-hyphen multi-line PDF spans in ClearScan text layers:** `pypdfium2` `splitlines()` keeps soft-hyphen-wrapped lines together as a single string spanning two visual baselines (`height ~26 pt`), causing single-line `PP-OCRv5` (`height=48 px`) to garble two stacked lines. Pin in Tasks 1 & 2 by splitting visual lines whenever character `y_mid` jumps by `> 6.0 pt`.
5. **Umbrella Part heading (`# DESTAN {: #ch-001}`) above multiple unanchored `# I. Bölüm` / `# II. Bölüm` verse books:** If `verse_lineno.py` splits only on `{: #ch-\d+}`, all child books merge into one giant section where counters fail to reset at `# II. Bölüm` and `len(cleaned) / best_chain > 950` disables verse numbering completely. Pin in Task 3 unit test (`multi` in `[MD-EPUB-VERSE]`).

---

### Task 1: Implement `[PDF-MD-LAYOUT]` (`modules/pdf_layout.py`) and wire `[PDF-MD-FOOT]` & `[MD-EPUB-HEAD]` (`modules/structure_norm.py`)

**Files:**
- Create: `modules/pdf_layout.py`
- Modify: `modules/structure_norm.py`

**Interfaces:**
- Consumes: `pdf_path: Path | str | None`
- Produces in `modules/pdf_layout.py`:
  - `FootnoteZone(NamedTuple)`: `(pno: int, is_cont: bool, body_first: str, body_last: str, fn_text: str)`
  - `ChapterOpening(NamedTuple)`: `(page_idx: int, title: str, key: str, roman_num: int | None)`
  - `MarginCounter(NamedTuple)`: `(page_idx: int, val: int, y_mid: float, verse_line: str, side: str)`
  - `BookLayoutProfile(NamedTuple)`:
    - `pdf_path: str`
    - `pdf_fingerprint: str`
    - `imprint_end_page: int`
    - `toc_pages: tuple[int, ...]`
    - `running_header_keys: frozenset[str]`
    - `part_divider_pages: tuple[tuple[int, str], ...]`
    - `part_divider_keys: frozenset[str]`
    - `chapter_openings: tuple[ChapterOpening, ...]`
    - `footnote_zones: list[FootnoteZone]`
    - `verse_margin_counters: tuple[MarginCounter, ...]`
  - `extract_book_layout(pdf_path: Path | str | None) -> BookLayoutProfile | None`
  - `fuzzy_layout_key(text: str) -> str`
- Produces in `modules/structure_norm.py`:
  - `normalize_heading_hierarchy(markdown_text: str, doc_hint: str = "", pdf_path: Path | str | None = None) -> str`

- [ ] **Step 1: Write the failing test**

Run:
```bash
. .venv/bin/activate && python -c "
from pathlib import Path
from modules.pdf_layout import extract_book_layout
from modules.structure_norm import normalize_heading_hierarchy

il_pdf = next(Path('data').glob('*lyada*.pdf'))
tr_pdf = next(Path('data').glob('*Troya*.pdf'))
ar_pdf = Path('data/argonautika.pdf')

il = extract_book_layout(il_pdf)
tr = extract_book_layout(tr_pdf)
ar = extract_book_layout(ar_pdf)

assert 'ilyada' in il.part_divider_keys and 'onsoz' in il.part_divider_keys, il.part_divider_keys
assert 'ilyada' in il.running_header_keys and 'onsoz' in il.running_header_keys, il.running_header_keys
assert len(il.chapter_openings) >= 28, len(il.chapter_openings)
assert any(c.side == 'left' and c.val == 5 for c in il.verse_margin_counters)
assert 'misir' not in tr.part_divider_keys, tr.part_divider_keys
assert 'argonautika' in ar.part_divider_keys and any(c.side == 'right' for c in ar.verse_margin_counters)
assert sum(1 for z in ar.footnote_zones if z.fn_text) >= 50

s = "# İlyada'da Geçen Adlar {: #ch-010}\n\n#### A\n\nAKHİLLEUS Yiğit.\n\n#### Illyada'da Geçen Adlar\n\n#### D\n\nDARDANOS Kral.\n"
out = normalize_heading_hierarchy(s, pdf_path=il_pdf)
assert 'Illyada' not in out and '## A' in out and '## D' in out, out
print('PASS')
"
```

- [ ] **Step 2: Run test to verify it fails**

Expected: `ModuleNotFoundError: No module named 'modules.pdf_layout'`.

- [ ] **Step 3: Implement `modules/pdf_layout.py` (`# @start PDF-MD-LAYOUT` / `# @end PDF-MD-LAYOUT`) and update `modules/structure_norm.py`**

1. Create `modules/pdf_layout.py` wrapped in `# @start PDF-MD-LAYOUT` .. `# @end PDF-MD-LAYOUT`:
   - Implement `fuzzy_layout_key(text: str) -> str` folding Turkish characters (`ı/İ/I/l/1 -> i`, `0 -> o`, `ş -> s`, `ğ -> g`, `ü -> u`, `ö -> o`, `ç -> c`, `â -> a`, `î -> i`, `û -> u`), stripping `1/` / `//` leading OCR slash artifacts (`1/yada -> ilyada`, `//yada -> ilyada`), and keeping `[a-z]`.
   - Cache `BookLayoutProfile` in `_LAYOUT_CACHE: dict[tuple[str, int, int], BookLayoutProfile]` keyed by `(str(p.resolve()), st.st_mtime_ns, st.st_size)` with `pdf_fingerprint = hashlib.sha1(f"{p.name}:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()[:16]`.
   - Single-pass `pypdfium2` page loop (explicitly calling `tp.close()` and `page.close()` inside `try/finally` per page before `pdf.close()`):
     - Measure image object area (`obj.type == 3`, `bbox = obj.get_bounds()`, summing `(x1 - x0) * (y1 - y0)` for images inside page bounds); mark `is_figure_page = img_area > 0.35 * w * h`.
     - Collect horizontal rule segments in the lower half of the page (`0.05 * h < y < 0.62 * h`, `height <= 3.5 pt`, `width >= 25 pt`) from path/image-strip objects using the exact colinear-segment merging logic previously in `structure_norm.py:_scan_pdf_open`, so `footnote_zones` produces identical `FootnoteZone(pno, is_cont, body_first, body_last, fn_text)` records.
     - Group `tp.get_text_range(0, n_chars)` into physical visual lines `(text, x0, y0, x1, y1)`: split on `\r`/`\n`, ignore `\ufffe`/`\x02`/`\u00ad`, and split mid-line whenever `abs(ym - prev_ym) > 6.0` so soft-hyphen wraps never merge two visual baselines. Filter out page folios at `ym < 0.065 * h` or `ym > 0.96 * h` matching bare Roman/Arabic page numbers.
     - **Imprint & TOC pages:** Flag pages matching `\bISBN\b|Sertifika\s+No|\b\d+\.\s*BASIM\b|©|yayın\s+hakları|www\.` in the first `min(12, n_pages // 3)` pages to set `imprint_end_page`. Detect `İçindekiler` start page (`fuzzy_layout_key(L0) == "icindekiler"`) and consecutive pages containing `>= 3` leader-dot or trailing-page-number rows as `toc_pages`.
     - **Running headers:** Cluster `fuzzy_layout_key(L0)` across all body pages where `y1 / h >= 0.89` and `len(L0) <= 60` (excluding `toc_pages` and bare numbers). Any cluster with total count `>= 3` (at exact key or `SequenceMatcher >= 0.76`) contributes to `running_header_keys`, and marks those pages `has_running_header = True`.
     - **Part dividers:** Any page after `imprint_end_page` not in `toc_pages` and not `is_figure_page` with `1 <= len(alpha_lines) <= 2` (ignoring non-Turkish symbol border lines like `EiE;E:<:...` where `< 45%` of non-space chars are `[A-Za-zÇĞİÖŞÜçğıöşü]`), `2 <= len(clean_letters) <= 45`, and no sentence-ending `.!?` is recorded in `part_divider_pages` and `part_divider_keys` (folding spaced letters like `İL YADA -> ilyada`, `H ERA KLES -> herakles`).
     - **Chapter openings:** Any non-figure, non-TOC, non-part-divider page after `imprint_end_page` with `not has_running_header` where `L0` has `len(L0) <= 90` and either `y1 / h <= 0.88` (chapter sinkage) or `(len(vlines) >= 2 and (y0_L0 - y1_L1) >= 0.055 * h)` (display drop) is recorded as `ChapterOpening(pi, L0, fuzzy_layout_key(L0), roman_num)`.
     - **Verse margin counters (`left` and `right`):** On each body page (above any footnote rule), estimate `body_x0 = percentile_20(x0 of alpha lines)` and `body_x1 = percentile_80(x1 of alpha lines)`. Detect numeric/OCR-digit counter tokens (`5..5000`) either as standalone margin boxes (`x1 <= body_x0 - 4.0` -> `side="left"` or `x0 >= max(0.70 * w, body_x1 + 4.0)` -> `side="right"`) aligned within `|ym_line - ym_num| <= 5.0 pt` of a verse line, or line-leading left-margin counters where the digit box starts `>= 8.0 pt` left of the body column's median `x0`, recording `MarginCounter(pi, val, ym, verse_line, side)`.
2. Update `modules/structure_norm.py`:
   - Replace `_scan_pdf_open` / `_PDF_LAYOUT_CACHE` in `modules/structure_norm.py` with `extract_book_layout(pdf_path).footnote_zones` from `modules.pdf_layout` (keeping `_PdfPageInfo = FootnoteZone` alias for clean internal compatibility).
   - Add optional `pdf_path: Path | str | None = None` to `normalize_heading_hierarchy(markdown_text: str, doc_hint: str = "", pdf_path: Path | str | None = None) -> str`: merge `layout.running_header_keys` into `running_keys` when `layout := extract_book_layout(pdf_path)` is available, and normalize `1/` / `//` OCR prefix slashes in `_fuzzy_key` (`1/yada`, `//yada`, `Illyada` -> `ilyada`) so mid-chapter running headers (`#### 1/yada`, `#### XXIV. Bölüm`, `#### Illyada'da Geçen Adlar`) are stripped deterministically.

- [ ] **Step 4: Run test to verify it passes**

Run the Step 1 test + `[PDF-MD-FOOT]` and `[MD-EPUB-HEAD]` spec verification commands:
```bash
. .venv/bin/activate && ruff check modules/pdf_layout.py modules/structure_norm.py && python -c "from pathlib import Path; from modules.pdf_layout import extract_book_layout; il=extract_book_layout(next(Path('data').glob('*lyada*.pdf'))); ar=extract_book_layout(Path('data/argonautika.pdf')); assert 'ilyada' in il.part_divider_keys and 'ilyada' in il.running_header_keys and len(il.chapter_openings)>=28 and any(c.side=='left' for c in il.verse_margin_counters); assert 'argonautika' in ar.part_divider_keys and any(c.side=='right' for c in ar.verse_margin_counters) and sum(1 for z in ar.footnote_zones if z.fn_text)>=50; print('PASS')"
```
Expected: `PASS`.

- [ ] **Step 5: Commit**

```bash
git add modules/pdf_layout.py modules/structure_norm.py
git commit -m "Add unified 2D PDF BookLayoutProfile analyzer and wire footnote/header consumers"
```

---

### Task 2: Implement `[PDF-MD-GLYPH]` adaptive ClearScan corruption probe & bidirectional `(PDF, OCR)` line reconciliation

**Files:**
- Modify: `modules/glyph_repair.py`
- Modify: `modules/pdf2md.py`

**Interfaces:**
- Consumes: `pdf_path: str | Path`, `markdown: str`, `extract_book_layout` from `modules/pdf_layout.py`
- Produces in `modules/glyph_repair.py`:
  - `reconcile_visual_line(pdf_text: str, ocr_text: str, sup_tokens: set[str] | frozenset[str] = frozenset()) -> str`
  - `repair_markdown(pdf_path: str | Path, markdown: str) -> tuple[str, RepairReport]`

- [ ] **Step 1: Write the failing test**

Run:
```bash
. .venv/bin/activate && python -c "
from pathlib import Path
from modules.glyph_repair import reconcile_visual_line, _probe_clearscan_corruption

rec = reconcile_visual_line(
    \"Peleusoğlu Aklleus'un öfesini İonya'da artık gönderdi.19\",
    \"Peleusoğlu Akhilleus'un öfkesini Ionya'da artk gönderdi.\",
    sup_tokens={'19'},
)
assert \"Akhilleus'un\" in rec and 'öfkesini' in rec and \"İonya'da\" in rec and 'artık' in rec and '19' in rec, rec

il_pdf = next(Path('data').glob('*lyada*.pdf'))
ar_pdf = Path('data/argonautika.pdf')
assert _probe_clearscan_corruption(il_pdf) is True
assert _probe_clearscan_corruption(ar_pdf) is False
print('PASS')
"
```

- [ ] **Step 2: Run test to verify it fails**

Expected: `ImportError: cannot import name 'reconcile_visual_line' from 'modules.glyph_repair'`.

- [ ] **Step 3: Implement ClearScan probe, single-render NumPy line slicing, and `reconcile_visual_line` in `modules/glyph_repair.py` + `modules/pdf2md.py`**

1. **Split `\ufffe`/`\x02` soft-hyphen visual lines in `_scan_pdf_open`:**
   - Break `cur` into a new visual line whenever `abs(ym - prev_ym) > 6.0` (in addition to `\r\n`), and record superscript digit/symbol tokens `sup_tokens` on each line whenever trailing/inline charboxes have `(b[3] - b[1]) < 0.80 * median_line_h` or `b[1] > median_y0 + 0.18 * median_line_h`.
2. **Implement `reconcile_visual_line(pdf_text, ocr_text, sup_tokens=frozenset()) -> str`:**
   - Clean HTML tags via `_norm_ocr` (preserving Turkish `â`, `î`, `Â`, `Î`, `Û` unless stem-internal `Î`+consonant OCR glitch).
   - Tokenize `pdf_words = pdf_text.split()` and `ocr_words = ocr_text.split()`, aligning with `SequenceMatcher(None, [_ascii_fold(w) for w in pdf_words], [_ascii_fold(w) for w in ocr_words])`:
     - On `equal` or `1-to-1` / `k-to-1` `replace` (e.g. split words `İsa' dan -> İsa'dan`, `Y aşaöyker -> Yaşamöyküleri`, `Aklleus'un -> Akhilleus'un`):
       - Reject any `ocr_w` failing `_has_foreign_letters(ocr_w)` or `_bad(ocr_w)`.
       - Detach any trailing superscript callout `sup_sfx` in `sup_tokens` from `pdf_w` (`gönderdi.19` -> core `gönderdi.` + `sup_sfx="19"`), reconcile core word, then re-attach `sup_sfx`!
       - **Diacritic & vowel protection:** If `pdf_w` has no `_bad(pdf_w)` and `_ascii_fold(ocr_w) == _ascii_fold(pdf_w)` (same letters modulo diacritics), keep `pdf_w`'s Turkish diacritics (`İ`, `ı`, `ş`, `ğ`, `ü`, `ö`, `ç`) where `ocr_w` dropped them (`İonya'da` over `Ionya'da`), while adopting `Â`/`â`/`î`/`û` or healing `ı -> i` / `rn -> m` / `c -> d` when OCR improves word cleanliness. If `len(_ascii_fold(ocr_w)) < len(_ascii_fold(pdf_w))` and `not _bad(pdf_w)` and `"rn"` not in `pdf_w` and `"ıı"` not in `pdf_w` (e.g. PDF `artık` vs OCR `artk`), keep `pdf_w`!
       - **Silent ClearScan drop healing:** Whenever `len(_ascii_fold(ocr_w)) > len(_ascii_fold(pdf_w))` and `_ascii_fold(pdf_w)` is an approximate subsequence of `_ascii_fold(ocr_w)` (`SequenceMatcher >= 0.62`, e.g. `Aklleus -> Akhilleus`, `öfesini -> öfkesini`, `yazmşlar -> yazmışlar`, `Kad -> Kadın`, `Siaa -> Silahlar`), adopt `ocr_w` (preserving surrounding punctuation/quotes)!
3. **Implement `_probe_clearscan_corruption(pdf_path) -> bool`:**
   - Sample up to `32` single-line body lines (`28 <= len(norm) <= 75`, non-all-caps, `0.15 * H < ym < 0.85 * H`) evenly spaced across the PDF, render once per sampled page (`scale=3.5`), run `_onnx_recognize`, and count lines with `conf >= 0.92` where at least one word in `ocr` strictly restores dropped letters (`len(_ascii_fold(ow)) > len(_ascii_fold(pw))` with `_ascii_fold(pw)` subsequence of `_ascii_fold(ow)`) or fixes `_bad(pw)`. Return `True` when `corrupt_lines / max(1, high_conf_lines) >= 0.12` (so `İlyada` ~81% and `Odysseia` ~38% trigger full ClearScan verification, while `Argonautika` stays on the fast targeted path!).
4. **Fast page-batched NumPy slicing + context-anchored Markdown splicing in ClearScan mode:**
   - When `_probe_clearscan_corruption(pdf_path)` is `True`:
     - Collect all visual lines across all pages (releasing `tp`/`page` handles cleanly).
     - Cache OCR per PDF in `/tmp/glyph_repair_{pdf_fingerprint}.json` (in addition to `/tmp/glyph_repair_ocr.json` for targeted jobs) so re-runs complete in `< 2s`.
     - For uncached lines on page `pi`, render `pdf[pi].render(scale=3.0).to_pil().convert("RGB")` **once**, convert to a NumPy array, slice all visual line crops `[y_top_px:y_bot_px, x0_px:x1_px]` on that page in memory, and batch across pages in width-sorted chunks (`batch_size=64`) through `_onnx_recognize`! Escalate only heading/TOC/rare/explicitly-`_bad` lines failing `_needs_surya` to Surya (`scale=4.5`) so body OCR stays fast (~2–3 min uncached for 691 pages on 6 CPU cores).
     - Reconcile every visual line via `reconcile_visual_line`, then apply repairs to `markdown`:
       1) Standalone headings (`# ...` .. `###### ...`) and TOC table cells (`| ... | ... |`) matched by `_ascii_fold` similarity (`>= 0.68`) in page order!
       2) Exact 2-to-4-word context-anchored phrase replacements `(w_{i-1} bad_w w_{i+1} -> w_{i-1} good_w w_{i+1})` and `(prev_w bad_w -> prev_w good_w)` across body text (healing context-dependent truncations like `uu canlarını -> ulu canlarını`, `atlarıı götdüler -> atlarını götürdüler`, `Aklleus'un öfesini -> Akhilleus'un öfkesini` without false global collisions), followed by unique token replacements!
5. **Update `modules/pdf2md.py` (`convert_pdf`):**
   - Call `extract_book_layout(input_path)` before `repair_markdown` / `normalize_footnotes_and_breaks` so the layout cache is warm for the entire conversion.

- [ ] **Step 4: Run test to verify it passes**

Run the Step 1 test + `[PDF-MD-GLYPH]` spec verification command:
```bash
. .venv/bin/activate && ruff check modules/glyph_repair.py modules/pdf2md.py && python -c "from modules.glyph_repair import _splice_markdown, reconcile_visual_line, LineJob; j_bad=LineJob('HASAN Ali YÜCEL KLASİKLER DİZİSİ ','HASAN Ali YÜCEL KLASİKLER DİZİSİ',3,(0.0,0.0,10.0,10.0),28,True,frozenset()); out1,_,_=_splice_markdown('# HASAN Ali YÜCEL KLASİKLER DİZİSİ\n',[j_bad],['HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ']); assert 'Ä' not in out1; rec=reconcile_visual_line(\"Peleusoğlu Aklleus'un öfesini İonya'da gönderdi.19\", \"Peleusoğlu Akhilleus'un öfkesini Ionya'da gönderdi.\", sup_tokens={'19'}); assert \"Akhilleus'un öfkesini\" in rec and \"İonya'da\" in rec and '19' in rec, rec; print('PASS')"
```
Expected: `PASS`.

- [ ] **Step 5: Commit**

```bash
git add modules/glyph_repair.py modules/pdf2md.py
git commit -m "Add ClearScan corruption probe and bidirectional visual-line OCR reconciliation"
```

---

### Task 3: Unify `[MD-EPUB-TOC]`, `[MD-EPUB-VERSE]`, and `[MD-EPUB-CHAP]` (`modules/contents_toc.py`, `modules/verse_lineno.py`, `modules/mark2epub.py`) on `BookLayoutProfile`

**Files:**
- Modify: `modules/contents_toc.py`
- Modify: `modules/verse_lineno.py`
- Modify: `modules/mark2epub.py`

**Interfaces:**
- Consumes: `extract_book_layout`, `BookLayoutProfile` from `modules/pdf_layout.py`
- Produces:
  - `link_contents(markdown: str, pdf_path: Path | str | None = None) -> tuple[str, list[TocEntry]]` in `modules/contents_toc.py`
  - `format_verse_line_numbers(md: str, pdf_path: Path | str | None = None) -> str` in `modules/verse_lineno.py`
  - `_prepare_markdown`, `get_chapter_XML`, `render_markdown_spines` in `modules/mark2epub.py`

- [ ] **Step 1: Write the failing test**

Run:
```bash
. .venv/bin/activate && python -c "
from pathlib import Path
from modules.contents_toc import link_contents
from modules.verse_lineno import format_verse_line_numbers
from modules.mark2epub import render_markdown_spines

# 1. Zero hardcoded 'odysseia' in contents_toc.py + Ilyada 24-book TOC & spine split!
assert 'odysseia' not in Path('modules/contents_toc.py').read_text().lower()
il_dir = next(Path('data').glob('*lyada*')).parent / next(p.stem for p in Path('data').glob('*lyada*.pdf'))
il_md_p = next(il_dir.glob('*.md'))
il_pdf_p = next(Path('data').glob('*lyada*.pdf'))
iout, ient = link_contents(il_md_p.read_text(), pdf_path=il_pdf_p)
bolums = [e for e in ient if 'Bölüm' in e.title]
assert len(bolums) == 24 and all(e.anchor and e.level == 2 for e in bolums), (len(bolums), bolums[:4])

# 2. Multi-book verse reset under Part heading + '- S' / '- 2S' OCR counters
multi = '# DESTAN {: #ch-001}\n\n# I. Bölüm\n\n- S a\n- 1 O b\n- 15 c\n- 20 d\n- 2S e\n\n# II. Bölüm\n\n5 f\n10 g\n15 h\n20 i\n25 j\n'
mout = format_verse_line_numbers(multi)
assert mout.count('>5<') == 2 and mout.count('>25<') == 2, mout
print('PASS')
"
```

- [ ] **Step 2: Run test to verify it fails**

Expected: `AssertionError` (`'odysseia'` is present in `modules/contents_toc.py`, `bolums` has `anchor == ''`, and `mout` has `0` or merged verse counters).

- [ ] **Step 3: Refactor `modules/contents_toc.py`, `modules/verse_lineno.py`, and `modules/mark2epub.py`**

1. **`modules/contents_toc.py` (`[MD-EPUB-TOC]`):**
   - Replace `_MAJOR_SECTIONS = {"onsoz", "odysseia", "ekler", "ek", "takdim", "giris"}` with generic structural labels `_GENERIC_PARTS = {"onsoz", "giris", "takdim", "ek", "ekler", "sonsoz", "kaynakca", "dizin", "notlar"}` — **zero** work titles!
   - Obtain `layout = extract_book_layout(pdf_path)` at the start of `link_contents`. Define `_is_part_slug(clean_title, has_page, roman_hint, next_has_roman, layout)`:
     - `True` when `_slug(clean_title) in _GENERIC_PARTS`, OR `fuzzy_layout_key(clean_title) in layout.part_divider_keys` (when `layout` exists and `not roman_hint` and (`not has_page` or `clean_title.isupper()`)), OR (`not has_page` and `not roman_hint` and (`clean_title.isupper()` or `next_has_roman`)).
   - **Heal sequential Roman prefixes in TOC items (`_heal_toc_romans(items)`):**
     - Prevent table-continuation row merging (`while cur.kind == "table" ...`) whenever `cur` or `nxt` matches `_BOLUM` / `_BOOK_CHAP_RE` (so `| I. Bölüm | |` .. `| XVII. Bölüm | |` are never glued together into a giant joined row!).
     - Across consecutive `items` whose title ends in `Bölüm` / `Kitap` (or has `roman_hint`), repair OCR-corrupted Roman prefixes (`IVI -> IV`, duplicate `XII, XII -> XI, XII`, `X. Bölü` followed by `419, 433, 451, 473, 491, 521` -> `XIX..XXIV`) by monotonic sequence interpolation between clean Roman neighbors (`prev_num + 1`) and `len(run)` count matching!
   - **Support both paired (`# I. Bölüm` + `## Subtitle`) and standalone (`# I. Bölüm`) body targets in `_collect_body_targets(lines, end, layout=None)`:**
     - Filter out mid-chapter running headers (`lvl >= 3` matching `layout.running_header_keys` or repeating `>= 3` times across `lines`, plus trailing `lvl >= 3` `#### XXIV. Bölüm` after `# XXIV. Bölüm` already appeared!).
     - When `bm := _BOLUM.match(clean_txt)` (or `_BOOK_CHAP_RE` with bare `<Roman>. Kitap|Bölüm`):
       - If followed immediately by a subtitle heading (`not between and lvl2 <= 3 and not _BOLUM.match(txt2)`), emit composite `_BodyTarget(n, n2, 1, rnum, clean_txt2)` (preserving *Odysseia*'s behavior).
       - Otherwise emit standalone `_BodyTarget(n, None, lvl, rnum, f"{_int_to_roman(rnum)}. Bölüm" if rnum else clean_txt)`!
     - **Prevent prose-essay chapter summaries from stealing poem chapter anchors:** If a Part-divider heading (`# İLYADA`, `# ODYSSEİA`, matching `layout.part_divider_keys` or standalone ALL-CAPS `# ` heading immediately preceding `# I. Bölüm|Kitap`) precedes a monotonic `I..N` (`>= 2`) chapter sequence, demote/exclude any earlier `<Roman>. Bölüm (...)` summary headings inside pre-divider prose essays from `targets` so the TOC's Part divider + `I..XXIV. Bölüm` entries align 100% to the poem itself!
   - **Boost bare `<Roman>. Bölüm|Kitap` similarity in `_sim_fast`:**
     - When `it_prep[2] is not None` (`toc_item` has `roman_hint`) and `target.roman_num is not None`:
       - If `toc_item` is a bare `<Roman>. Bölüm|Kitap` (`it_prep[0] in {"bolum", "kitap", ""}`): return `0.96` when `it_prep[2] == target.roman_num` and `0.10` when `it_prep[2] != target.roman_num`!
   - **Wire `layout` into `_synthesize_tocless_chapters`:** Merge `layout.running_header_keys` and `layout.part_divider_keys` when `layout` is present.
2. **`modules/verse_lineno.py` (`[MD-EPUB-VERSE]`):**
   - Partition sections in `format_verse_line_numbers` at **both** `{: #(?:icindekiler|arka-kapak|ch-\d+)}` anchors **and** standalone `^#\s+(?:[IVXLCDM\d]+\.\s*(?:Bölüm|Kitap|Kısım|Sahne))\b` headings so multi-book chapters always reset `prev = 0` per book even under an umbrella `# DESTAN {: #ch-001}` heading.
   - Update `_counter_regex`: allow `[5S]` for single-digit `5` when preceded by line-start list prefix `^[ \t]*-[ \t]+` (`- S Ayağı tez`), and ensure `2S` (`25`), `7 S O` (`750`), `1 O` (`10`) match in both bullet and plain-line positions.
   - Update `_scan_pdf_right_counters` -> use `extract_book_layout(pdf_path).verse_margin_counters` (both `right` and `left` sides) to relocate displaced margin counters via `y`-aligned `verse_line` matching.
3. **`modules/mark2epub.py` (`[MD-EPUB-CHAP]`):**
   - Pass `pdf_path=pdf_path` to `normalize_heading_hierarchy(markdown_data, doc_hint=md_filename, pdf_path=pdf_path)` inside `_prepare_markdown`.

- [ ] **Step 4: Run test to verify it passes**

Run the Step 1 test + `[MD-EPUB-TOC]` and `[MD-EPUB-VERSE]` spec verification commands:
```bash
. .venv/bin/activate && ruff check modules/contents_toc.py modules/verse_lineno.py modules/mark2epub.py && python -c "
from pathlib import Path
from modules.mark2epub import render_markdown_spines
il_dir = next(p.parent for p in Path('data').glob('*lyada*/*.md'))
il_md = next(il_dir.glob('*.md')).name
spines, _, toc = render_markdown_spines(il_dir, il_md, ['style.css'])
v_books = [sp.filename for sp in spines if 'class=\"verse-ln\"' in sp.xhtml]
assert len(spines) >= 34 and len(v_books) == 24, (len(spines), len(v_books))
print('PASS:', len(spines), len(v_books))
"
```
Expected: `PASS: 36 24` (or `>= 34` spines and `24` verse books on `İlyada`!).

- [ ] **Step 5: Commit**

```bash
git add modules/contents_toc.py modules/verse_lineno.py modules/mark2epub.py
git commit -m "Unify TOC, chapter splitting, and verse numbering on BookLayoutProfile"
```

---

### Task 4: Register `[PDF-MD-LAYOUT]` anchor, heal & rebuild `İlyada`, regression-verify all 5 books, and run `16/16` `SPEC.md` suite

**Files:**
- Modify: `anchor_map/anchors.jsonl`
- Modify: `project_specs/pdf_md/SPEC.md`
- Modify: `project_specs/md_epub/SPEC.md`
- Modify: `project_specs/PLAN.md`

**Interfaces:**
- Consumes: Tasks 1–3 implementations
- Produces: Sorted `anchor_map/anchors.jsonl` with 1-to-1 `@start`/`@end` parity across all modules, healed local `İlyada.md` + rebuilt `İlyada.epub` (untracked under `data/`), regression-verified `Odysseia`, `Argonautika`, `Troya`, and `Kahramanlar`, and `16/16` passing `SPEC.md` verification checks.

- [ ] **Step 1: Update `anchor_map/anchors.jsonl` and verify 1-to-1 `@start`/`@end` parity**

Add `PDF-MD-LAYOUT` (`code_file: "modules/pdf_layout.py"`, `spec_file: "project_specs/pdf_md/SPEC.md"`), move/update `PDF-MD-FOOT-SCAN` if relocated to `modules/pdf_layout.py`, update pseudocode summaries for modified components, sort `anchor_map/anchors.jsonl` by `id`, and run:
```bash
. .venv/bin/activate && python -c "
import json, re
from collections import Counter, defaultdict
from pathlib import Path
reg = {json.loads(l)['id']: json.loads(l) for l in Path('anchor_map/anchors.jsonl').read_text().splitlines() if l.strip()}
found = defaultdict(set)
for p in sorted(list(Path('modules').glob('*.py')) + [Path('main.py')]):
    t = p.read_text()
    s = re.findall(r'^\s*#\s*@start\s+([A-Za-z0-9_-]+)\s*$', t, re.M)
    e = re.findall(r'^\s*#\s*@end\s+([A-Za-z0-9_-]+)\s*$', t, re.M)
    assert Counter(s) == Counter(e), (p, s, e)
    for aid in s:
        found[aid].add(str(p))
for aid, row in reg.items():
    assert row['code_file'] in found[aid], (aid, row, found[aid])
assert set(reg) == set(found), (set(reg) ^ set(found))
print('ANCHORS PARITY OK:', len(reg))
"
```
Expected: `ANCHORS PARITY OK: 30`.

- [ ] **Step 2: Heal `İlyada.md`, rebuild `İlyada.epub`, and verify all 5 books (`İlyada`, `Odysseia`, `Argonautika`, `Troya`, `Kahramanlar`)**

Run `repair_markdown` + `sanitize_marker_markdown` + `normalize_footnotes_and_breaks` on `data/Homeros İlyada İş Bankası Yayınları (1)/Homeros İlyada İş Bankası Yayınları (1).md` against `data/Homeros İlyada İş Bankası Yayınları (1).pdf`, rebuild `Homeros İlyada İş Bankası Yayınları (1).epub` via `mark2epub.main(..., interactive=False)`, and assert:
- **`İlyada.epub`:** `>= 34` spines, `24` verse-numbered `Bölüm` spines (`I. Bölüm` .. `XXIV. Bölüm`) each starting at `5` with continuous `5`-step `<span class="verse-ln">` sequences (`0` gaps!), `"HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ"` and `"Akhilleus'un öfkesini"` healed in EPUB text, `0` leaked `1/yada` / `//yada` / `Illyada'da Geçen Adlar` running headers, `>= 18` EPUB 3 `<aside>` footnotes, `0` raw `[^fn-`, and `0` XHTML errors!
- **4-book regression (`Odysseia`, `Argonautika`, `Troya`, `Kahramanlar`):**
  - `Odysseia`: `>= 35` spines, `24` verse books (`step=5`), `>= 14` `<aside>` footnotes, `0` XHTML errors.
  - `Argonautika`: `7` spines, `4` verse books (`[1360, 1275, 1405, 1780]`), `>= 105` `<aside>` footnotes, `0` XHTML errors.
  - `Troya`: `76` spines, `169` `<aside>` footnotes, `0` XHTML errors.
  - `Kahramanlar`: `105` spines, `321` `<aside>` footnotes, `0` XHTML errors.

- [ ] **Step 3: Run static checks and all `16/16` `SPEC.md` verification blocks**

```bash
. .venv/bin/activate && ruff check --select E9,F modules/ main.py anchor_map/ && python -m compileall -q modules/ main.py anchor_map/ && python -u -c '
import re, subprocess, sys
from pathlib import Path
blocks = []
for spec in sorted(Path("project_specs").glob("*/SPEC.md")):
    txt = spec.read_text()
    m_v = re.split(r"^##\s+(?:\d+\.\s*)?Verification\b", txt, maxsplit=1, flags=re.M)
    if len(m_v) < 2:
        continue
    for m in re.finditer(r"###\s+([^\n]+)\n+```bash\n(.*?)```", m_v[1], re.S):
        blocks.append((spec.parent.name, m.group(1).strip(), m.group(2).strip()))
assert len(blocks) == 16, len(blocks)
for mod, title, cmd in blocks:
    r = subprocess.run(["zsh", "-lc", cmd], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"FAIL [{mod}] {title}:\n{r.stdout}\n{r.stderr}", file=sys.stderr)
        sys.exit(1)
    print(f"PASS [{mod}] {title}")
print(f"SUITE GREEN: {len(blocks)}/{len(blocks)}")
'
```
Expected: `SUITE GREEN: 16/16`.

- [ ] **Step 4: Commit specs, plan, and anchors**

```bash
git add anchor_map/anchors.jsonl project_specs/pdf_md/SPEC.md project_specs/md_epub/SPEC.md project_specs/PLAN.md
git commit -m "Update specs, plan, and anchors for unified PDF layout and ClearScan repair"
```
