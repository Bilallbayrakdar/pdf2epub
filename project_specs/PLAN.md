# PDF-IR & Device-Profiled EPUB Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the fragile `marker-pdf` + 6,000-LOC regex-patching pipeline with a clean, hardware-aware `MoganOCR-TR` + `pypdfium2` 2D geometry `BookIR` pipeline and device-profiled (`xteink-x4` / `standard`) EPUB 3 + EPUB 2 compiler for prose and classical verse books.

**Architecture:** PDFs are classified once via `pypdfium2` (`clean_digital` vs `needs_ocr`) and scanned into per-page 2D geometry (`PageGeom`). Clean digital PDFs extract styled spans directly; ClearScan/scanned PDFs run local `MoganOCR-TR` (auto-selecting Apple Silicon MLX, CUDA Transformers, or CPU `llama.cpp` GGUF with atomic per-page caching), then project clean OCR text back onto 2D physical lines to preserve every verse line break, margin line number, footnote rule, and superscript anchor in `book_ir.json`. A pure IR compiler renders per-chapter XHTML spines with hanging-indent small verse numbers (`<sup class="vn">` or `--unicode-sup`), block-anchored footnotes, dual nested TOCs, and strict XHTML + link integrity gating.

**Tech Stack:** Python 3.13 (`.venv`, managed via `uv`), `pypdfium2`, `lxml`, `Pillow`, `huggingface_hub`, `MoganOCR-TR` (`moganai/MoganOCR-TR-MLX-8bit` via `mlx-vlm` on Apple Silicon; `moganai/MoganOCR-TR-GGUF:Q8_0` via `llama-server` on CPU; `moganai/MoganOCR-TR` on CUDA).

**Spec:**
- `project_specs/OVERALL.md`
- `project_specs/pdf_ir/SPEC.md`
- `project_specs/epub_build/SPEC.md`
- `project_specs/xhtml_gate/SPEC.md`

## Global Constraints

- Zero hardcoded book, author, or publisher titles anywhere in code.
- Always activate `.venv` before running Python commands; install Python packages only via `uv add`.
- Remove any temporary test scripts after verification succeeds unless the user explicitly asks to keep them (use inline `python -c` assertions matching `SPEC.md` verification commands).
- Release `pypdfium2` page/textpage handles per iteration (`tp = None; page = None`) and call `pdf.close()` in `finally`.
- Strictly local inference (no paid cloud OCR APIs); terminate spawned `llama-server` processes in `finally`.
- `xteink-x4` CSS must never contain `display: table`, `display: table-cell`, `display: flex`, or `visibility: hidden`.
- Never place footnote or chapter target `id` attributes on `<span>` elements (block elements `<aside>`, `<p>`, `<h1>`–`<h3>` only, avoiding CrossPoint `#3798`).
- Every new component must include `# @start <ID>` / `# @end <ID>` anchors and be registered via `anchor_set` (never reusing legacy `PDF-MD-*` / `MD-EPUB-*` IDs).

## Review Focus

1. **Image-only scans / zero-text pages mixed into a PDF** (e.g. cover scans or pure-image *Divine Comedy* scans where `PageGeom.lines` is empty): classifier must route to `needs_ocr`, and verse projection must fall back cleanly to `MoganOCR-TR` line/counter segmentation without crashing or dropping content (pinned in Task 1 & Task 3).
2. **VLM repetition loops or max-token truncation on noisy pages**: `has_repetition_loop()` must trigger a single retry with `repetition_penalty=1.15`, and `verify_book_ir()` must surface any surviving repetition as a hard error (pinned in Task 2 & Task 4).
3. **VLM-omitted tiny inline footnote callouts (`*`, `¹`) on scanned pages** (observed on *İlyada* page 16 during pilot): `BookIR` assembler must fall back to `PageGeom.sup_anchors` to recover the anchor word and link `footnote_ref`, preventing orphaned footnotes (pinned in Task 3).
4. **Multi-book/canto verse counter resets & verse-vs-prose boundaries** (left-margin *İlyada*, right-margin *Argonautika*, tercet-grouped *Divine Comedy*): counters reset per chapter/canto, never leak across chapters, and cross-page prose rejoining must never merge `StanzaBlock` verse lines (pinned in Task 3 & Task 4).
5. **Xteink X4 Pro rendering traps**: zero `<span id>` targets, zero unsupported CSS properties (`display: table`/`flex`/`visibility: hidden`), working `<sup class="vn">` and `--unicode-sup` modes, and atomic `.epub.tmp` → `.epub` write on full gate pass (pinned in Task 5, Task 6 & Task 7).

---

### Task 1: `[PDF-IR-CLASS]` PDF Classifier & 2D Page Geometry Extractor

**Files:**
- Create: `modules/pdf_ir_extract.py`
- Reuse (read-only): `modules/pdf_layout.py`

**Interfaces:**
- Consumes: `modules.pdf_layout.extract_book_layout`, `modules.pdf_layout._extract_visual_segments`, `modules.pdf_layout.fuzzy_layout_key`
- Produces:
  - `PdfClassification(mode: Literal["clean_digital", "needs_ocr"], zero_text_ratio: float, corrupt_word_ratio: float, wide_glyph_ratio: float, sampled_pages: int)`
  - `StyledSpan(text: str, italic: bool, bold: bool, sup: bool)`
  - `SupAnchor(marker: str, prev_word: str, line_idx: int)`
  - `VisualLine(bbox: tuple[float, float, float, float], text: str, spans: tuple[StyledSpan, ...], margin_counter: int | None, gap_below: float)`
  - `FigureBox(page_index: int, bbox: tuple[float, float, float, float])`
  - `PageGeom(page_index: int, width: float, height: float, lines: tuple[VisualLine, ...], footnote_rule_y: float, is_cont_footnote: bool, is_verse_page: bool, sup_anchors: tuple[SupAnchor, ...], figures: tuple[FigureBox, ...])`
  - `classify_pdf(pdf_path: Path | str, force_ocr: bool = False, no_ocr: bool = False) -> PdfClassification`
  - `extract_page_geoms(pdf_path: Path | str, page_indices: list[int] | None = None) -> dict[int, PageGeom]`

- [ ] **Step 1: Verify failing import**

Run:
```bash
. .venv/bin/activate && python -c "from modules.pdf_ir_extract import classify_pdf, extract_page_geoms"
```
Expected: `FAIL` with `ModuleNotFoundError: No module named 'modules.pdf_ir_extract'`.

- [ ] **Step 2: Implement `modules/pdf_ir_extract.py`**

Implement `# @start PDF-IR-CLASS` ... `# @end PDF-IR-CLASS`:
- `classify_pdf()`:
  - Handle `force_ocr` / `no_ocr` overrides immediately.
  - Sample up to 24 pages linearly across `[int(0.10*n), int(0.95*n)]` (or all pages if `n <= 24`).
  - Measure:
    - `zero_text_ratio`: fraction of sampled pages with `< 40` non-whitespace chars.
    - `corrupt_word_ratio`: fraction of alphabetic words matching `\ufffd`, intraword punctuation/digits, or Turkish phonetic anomalies (vowel-less stems, invalid 4-consonant runs excluding Greek loan clusters `kh/ph/th/skh/khr/str/ntr`, impossible casing).
    - `wide_glyph_ratio`: across sampled alphabetic characters, fraction whose tight charbox width / loose height exceeds `max(1.35 * median_w[ch], median_w[ch] + 0.12)` (detects ClearScan `ri→m`/`rn→m` merged boxes).
  - Return `mode="needs_ocr"` if `zero_text_ratio >= 0.20 or corrupt_word_ratio >= 0.04 or wide_glyph_ratio >= 0.06`, else `"clean_digital"`.
- `extract_page_geoms()`:
  - Warm `layout = extract_book_layout(pdf_path)` once; map `footnote_zones` and `verse_margin_counters` by `page_index`.
  - For each target page (default all pages):
    - Extract visual segments via `_extract_visual_segments(tp, full_txt)`.
    - Extract per-char font name & flags via `FPDFText_GetFontInfo` (detect `Italic`/`Oblique` and `Bold`/`Black`/`Demibold`) and tight charbox height/baseline vs line median to flag `sup=True` (`ch_h < 0.80 * med_h` or `y0 > med_y0 + 0.16 * med_h`).
    - Coalesce consecutive characters with identical `(italic, bold, sup)` into `StyledSpan`s.
    - Record `SupAnchor(marker, prev_word, line_idx)` whenever a `sup=True` digit or `[*†‡§]` follows a word.
    - Attach `margin_counter` from `layout.verse_margin_counters` (matching `abs(y_mid - mc.y_mid) <= 6.0` and stripping the counter token from `VisualLine.text` when inline on the left margin).
    - Mark `is_verse_page = True` when the page has `>= 2` margin counters OR `>= 6` short body lines (`(x1 - x0) < 0.72 * body_max_w`) with non-terminal line endings.
    - Extract non-decorative image objects (`type == 3`, `bw >= 100 pt`, `bh >= 100 pt`) as `FigureBox`.
  - Handle 0-char image-only pages cleanly (`lines=()`, `is_verse_page=False`).

- [ ] **Step 3: Run verification (including Review Focus #1 — image-only page handling)**

Run:
```bash
. .venv/bin/activate && python -c "
from pathlib import Path
from modules.pdf_ir_extract import classify_pdf, extract_page_geoms
il = next(Path('data').glob('*lyada*.pdf'))
c_il = classify_pdf(il)
assert c_il.mode == 'needs_ocr', c_il
assert classify_pdf(il, no_ocr=True).mode == 'clean_digital'
g = extract_page_geoms(il, page_indices=[0, 5, 16, 87])
assert len(g) == 4
assert g[0].lines == ()  # cover / 0-text page handled cleanly
assert g[87].is_verse_page and any(l.margin_counter == 5 for l in g[87].lines), g[87]
assert g[16].footnote_rule_y > 0, g[16]
print('PASS', c_il)
"
```
Expected: `PASS PdfClassification(mode='needs_ocr', ...)`.

- [ ] **Step 4: Register anchor & commit**

Register `PDF-IR-CLASS` in `anchor_map`, then commit:
```bash
git add modules/pdf_ir_extract.py anchor_map/anchors.jsonl
git commit -m "feat(pdf-ir): add PDF text-layer classifier and 2D page geometry extractor"
```

---

### Task 2: `[PDF-IR-OCR]` Hardware-Aware `MoganOCR-TR` Backend & Resumable Cache

**Files:**
- Create: `modules/ocr_backend.py`

**Interfaces:**
- Consumes: `huggingface_hub.hf_hub_download`, `pypdfium2`
- Produces:
  - `detect_backend() -> Literal["mlx", "transformers", "llamacpp"]`
  - `effective_cpu_threads() -> int`
  - `has_repetition_loop(text: str) -> bool`
  - `OcrPageCache(cache_dir: Path, pdf_fp: str, model_id: str, dpi: int)` with `.get(page_idx: int) -> str | None` and `.put(page_idx: int, text: str) -> None`
  - `OcrSession(backend: str = "auto", dpi: int = 150, llama_bin: Path | None = None)` context manager with `.ocr_page(pdf_path: Path, page_idx: int, cache: OcrPageCache | None = None) -> str` and `.ocr_pages(pdf_path: Path, page_indices: list[int], cache_dir: Path) -> dict[int, str]`

- [ ] **Step 1: Verify failing import**

Run:
```bash
. .venv/bin/activate && python -c "from modules.ocr_backend import detect_backend, has_repetition_loop, OcrPageCache, OcrSession"
```
Expected: `FAIL` with `ModuleNotFoundError`.

- [ ] **Step 2: Implement `modules/ocr_backend.py`**

Implement `# @start PDF-IR-OCR` ... `# @end PDF-IR-OCR`:
- `effective_cpu_threads()`: parse `/sys/fs/cgroup/cpu.max` (`quota / period`) on Linux, clamping to `[1, os.cpu_count()]`.
- `detect_backend()`:
  - If `sys.platform == "darwin"` and `platform.machine() == "arm64"` and `importlib.util.find_spec("mlx_vlm")`: return `"mlx"`.
  - If `torch.cuda.is_available()` (guarded import): return `"transformers"`.
  - Else: return `"llamacpp"`.
- `has_repetition_loop(text: str)`: return `True` if any non-whitespace substring of length `>= 30` repeats `>= 4` times consecutively or `>= 6` times total in `text` (using rolling window / regex `r"(.{30,}?)\1{3,}"` plus line-frequency check).
- `OcrPageCache`: stores JSON `{"pdf_fp": ..., "page_idx": ..., "model_id": ..., "dpi": ..., "text": ...}` at `cache_dir / f"p{page_idx:04d}.json"` via atomic write (`tmp.write_text(...); tmp.replace(dest)`). Cache hit requires matching `pdf_fp`, `model_id`, and `dpi`.
- `OcrSession`:
  - `llamacpp`: resolves `llama-server` binary (from `llama_bin`, `$LLAMA_SERVER_BIN`, `PATH`, or `~/.cache/pdf2epub/llama/llama-server` auto-downloaded on demand from latest `ggml-org/llama.cpp` release), downloads `moganai/MoganOCR-TR-GGUF` (`MoganOCR-TR-Q8_0.gguf` + `mmproj-MoganOCR-TR-F16.gguf`) via `hf_hub_download`, spawns `llama-server` on an ephemeral localhost port with `--image-max-tokens 1536 -c 8192 -t {effective_cpu_threads()}` (`stderr=subprocess.DEVNULL` so pipes never deadlock!), waits for `/health`, and sends base64 150-DPI PNG requests with `temperature=0`, `chat_template_kwargs={"enable_thinking": False}`, `max_tokens=4000`, prompt `"Sayfayı markdown olarak yaz."`. On `has_repetition_loop(txt)` or `finish_reason == "length"`, retries once with `repeat_penalty=1.15`. Terminates subprocess cleanly in `__exit__`.
  - `mlx`: loads `moganai/MoganOCR-TR-MLX-8bit` via `mlx_vlm.load` / `mlx_vlm.generate`, same prompt & retry logic.
  - `transformers`: loads `moganai/MoganOCR-TR` (`bfloat16`, `device_map="auto"`), same prompt & retry logic.

- [ ] **Step 3: Run verification (including Review Focus #2 — repetition loop detection & retry)**

Run:
```bash
. .venv/bin/activate && python -c "
import tempfile
from pathlib import Path
from modules.ocr_backend import detect_backend, effective_cpu_threads, has_repetition_loop, OcrPageCache
assert detect_backend() in ('mlx', 'transformers', 'llamacpp')
assert 1 <= effective_cpu_threads() <= 128
assert has_repetition_loop('Bu satır tekrar ediyor uzun bir şekilde. ' * 5)
assert not has_repetition_loop('Söyle tanrıça, Peleusoğlu Akhilleus\'un öfkesini söyle.')
d = Path(tempfile.mkdtemp())
c = OcrPageCache(d, 'fp1', 'mogan-q8', 150)
assert c.get(87) is None
c.put(87, 'I. Bölüm\nSöyle tanrıça')
assert c.get(87) == 'I. Bölüm\nSöyle tanrıça'
# Cache invalidated on model/dpi change
c2 = OcrPageCache(d, 'fp1', 'mogan-q8', 200)
assert c2.get(87) is None
print('PASS', detect_backend(), effective_cpu_threads())
"
```
Expected: `PASS llamacpp 6` (on this container).

- [ ] **Step 4: Register anchor & commit**

Register `PDF-IR-OCR` in `anchor_map`, then commit:
```bash
git add modules/ocr_backend.py anchor_map/anchors.jsonl
git commit -m "feat(pdf-ir): add hardware-aware MoganOCR-TR backend and atomic page cache"
```

---

### Task 3: `[PDF-IR-MODEL]` `BookIR` Schema & Geometry-Aligned Book Assembler

**Files:**
- Create: `modules/book_ir.py`

**Interfaces:**
- Consumes: `modules.pdf_layout.extract_book_layout`, `modules.pdf_ir_extract.PageGeom`, `modules.pdf_ir_extract.VisualLine`, `modules.pdf_ir_extract.SupAnchor`
- Produces:
  - Dataclasses: `Metadata`, `TextRun`, `VerseLine`, `HeadingBlock`, `ParagraphBlock`, `StanzaBlock`, `TableBlock`, `FigureBlock`, `FootnoteDef`, `TocNode`, `Section`, `BookIR`
  - `save_ir(ir: BookIR, path: Path | str) -> Path`
  - `load_ir(path: Path | str) -> BookIR`
  - `export_markdown(ir: BookIR) -> str`
  - `project_ocr_to_verse_lines(pdf_lines: list[str], margin_counters: list[int | None], ocr_text: str, line_gaps: list[float] | None = None) -> list[VerseLine]`
  - `recover_footnote_callouts(blocks: list, footnotes: list[FootnoteDef], sup_anchors: list[SupAnchor]) -> None`
  - `assemble_book_ir(pdf_path: Path | str, geoms: dict[int, PageGeom], ocr_pages: dict[int, str] | None, images_dir: Path, metadata: Metadata | None = None) -> BookIR`

- [ ] **Step 1: Verify failing import**

Run:
```bash
. .venv/bin/activate && python -c "from modules.book_ir import BookIR, project_ocr_to_verse_lines, assemble_book_ir, save_ir, load_ir"
```
Expected: `FAIL` with `ModuleNotFoundError`.

- [ ] **Step 2: Implement `modules/book_ir.py`**

Implement `# @start PDF-IR-MODEL` ... `# @end PDF-IR-MODEL`:
- Typed JSON-serializable dataclasses with explicit `"type"` discriminator on `Block` variants (`"heading"`, `"paragraph"`, `"stanza"`, `"table"`, `"figure"`) so `load_ir(save_ir(ir)) == ir` round-trips losslessly.
- `project_ocr_to_verse_lines(pdf_lines, margin_counters, ocr_text, line_gaps=None)`:
  - Strip embedded periodic counter digits from `ocr_text` where they correspond to `margin_counters`.
  - **Image-only fallback (Review Focus #1):** when `pdf_lines` is empty, split `ocr_text` on newlines / embedded periodic counters and emit one `VerseLine` per line.
  - **Hybrid projection:** tokenize `ocr_text` and each `pdf_line`, compute normalized ASCII-folded character lengths per PDF line, and use monotonic DP (maximizing token-to-line character-fold similarity + boundary alignment) to partition clean OCR tokens into exactly `len(pdf_lines)` lines, attaching each `margin_counters[i]` as `VerseLine.line_num`. Preserve inline italic/emphasis spans (`*...*` from OCR) as `TextRun(italic=True)`.
- `recover_footnote_callouts(blocks, footnotes, sup_anchors)` (Review Focus #3):
  - For each `FootnoteDef` in a page/section, search preceding `ParagraphBlock`/`StanzaBlock` runs for an explicit callout (`<sup>k</sup>`, `*`, `†`).
  - When absent (e.g., VLM omitted `*` on *İlyada* page 16), look up matching `SupAnchor` by marker (`*` or digit) and match `SupAnchor.prev_word` (fuzzy ASCII-fold similarity `>= 0.72`) inside the block's text, splitting the `TextRun` right after that word to insert `TextRun("", footnote_ref=fn.id)`.
  - If still unmatched, attach `footnote_ref` at the end of the nearest preceding body block before the footnote rule rather than leaving an orphan.
- `assemble_book_ir()`:
  - Strip `<header>...</header>`, `<footer>...</footer>`, bare page numbers, and `layout.running_header_keys`.
  - Parse printed `İçindekiler` HTML/Markdown tables on `layout.toc_pages` into hierarchical `TocNode`s (part dividers `level=1`, numbered books/cantos `level=2`), aligned monotonically to `layout.part_divider_pages` + `layout.chapter_openings` (or synthesized from `chapter_openings` when TOC-less).
  - Partition each page into body vs bottom footnotes using `PageGeom.footnote_rule_y` + MoganOCR footnote blocks; merge cross-page footnote continuations (`is_cont_footnote` or prior footnote lacking terminal punctuation); assign chapter-scoped IDs `fn-{sec_idx}-{seq}` (resetting per section).
  - On verse sections: group consecutive `VerseLine`s into `StanzaBlock`s split wherever `gap_below > 1.35 * median_line_gap`; validate/reset verse `line_num` per book/canto (Review Focus #4).
  - On prose sections: rejoin paragraphs split across page turns/lifted footnotes when the previous paragraph lacks terminal punctuation (and de-hyphenate `word-\ncontinuation`); **never** merge `StanzaBlock`s (Review Focus #4).
  - Classify italic-only standalone lines / canto arguments / speaker labels as `ParagraphBlock(..., role="subtext")`.
  - Crop non-decorative `FigureBox` regions into `images_dir` (filtering `< 200px` or `< 100k px²` or blank scans) and emit `FigureBlock`.
- `export_markdown(ir)`: clean, readable Markdown export for optional human inspection.

- [ ] **Step 3: Run verification (including Review Focus #1, #3, #4)**

Run:
```bash
. .venv/bin/activate && python -c "
import tempfile
from pathlib import Path
from modules.book_ir import (
    BookIR, Metadata, Section, ParagraphBlock, StanzaBlock, VerseLine,
    TextRun, FootnoteDef, TocNode, project_ocr_to_verse_lines,
    recover_footnote_callouts, save_ir, load_ir, export_markdown,
)
from modules.pdf_ir_extract import SupAnchor

# 1. Hybrid verse projection (Ilyada p87 real strings)
pdf_lines = [
    \"Söyle tanrıça, Peleusoğlu Aklleus'un öfesini söyle.\",
    'Acı üstüne acıyı Akhalara o kaheden öfke getdi,',
    \"5 Buyruğu yerine geliyordu Zeus'un,\",
]
ocr = \"Söyle tanrıça, Peleusoğlu Akhilleus'un öfkesini söyle. Acı üstüne acıyı Akhalara o kahreden öfke getirdi, 5 Buyruğu yerine geliyordu Zeus'un,\"
projected = project_ocr_to_verse_lines(pdf_lines, [None, None, 5], ocr)
assert len(projected) == 3
assert \"Akhilleus'un öfkesini\" in projected[0].plain_text() and projected[0].line_num is None
assert 'kahreden öfke getirdi' in projected[1].plain_text()
assert projected[2].line_num == 5 and projected[2].plain_text().startswith('Buyruğu')

# 2. Image-only fallback (Review Focus #1: empty pdf_lines)
fb = project_ocr_to_verse_lines([], [], 'İlk dize\n5 İkinci dize')
assert len(fb) == 2 and fb[1].line_num == 5

# 3. Dropped superscript callout recovery (Review Focus #3: Ilyada p16 pattern)
blocks = [ParagraphBlock([TextRun('Halikarnas Balıkçısı da bu görüşü savunmaktadır.')])]
fns = [FootnoteDef('fn-1-1', '*', [TextRun('Halikarnas Balıkçısı bu tezini yazmıştır.')])]
recover_footnote_callouts(blocks, fns, [SupAnchor('*', 'savunmaktadır', 0)])
assert any(r.footnote_ref == 'fn-1-1' for r in blocks[0].runs), blocks[0]

# 4. Lossless JSON round-trip
ir = BookIR(1, Metadata('İlyada', 'Homeros', 'tr'), [TocNode('I. Bölüm', 1, 'ch-001')], [Section('ch-001', 'I. Bölüm', '', 1, 'verse', [StanzaBlock(projected)], fns)], [])
p = Path(tempfile.mkdtemp()) / 'book_ir.json'
save_ir(ir, p)
assert load_ir(p) == ir
assert 'I. Bölüm' in export_markdown(ir)
print('PASS')
"
```
Expected: `PASS`.

- [ ] **Step 4: Register anchor & commit**

Register `PDF-IR-MODEL` in `anchor_map`, then commit:
```bash
git add modules/book_ir.py anchor_map/anchors.jsonl
git commit -m "feat(pdf-ir): add BookIR schema, verse line projection, and callout recovery"
```

---

### Task 4: `[PDF-IR-VERIFY]` Automated IR Quality & Continuity Verifier

**Files:**
- Create: `modules/ir_verify.py`

**Interfaces:**
- Consumes: `modules.book_ir.BookIR`, `modules.ocr_backend.has_repetition_loop`
- Produces:
  - `IrQualityReport(sections: int, verse_lines: int, prose_paragraphs: int, footnotes: int, figures: int, errors: list[str], warnings: list[str])`
  - `IrVerificationError(Exception)`
  - `verify_book_ir(ir: BookIR, strict: bool = False) -> IrQualityReport`

- [ ] **Step 1: Verify failing import**

Run:
```bash
. .venv/bin/activate && python -c "from modules.ir_verify import verify_book_ir, IrQualityReport, IrVerificationError"
```
Expected: `FAIL` with `ModuleNotFoundError`.

- [ ] **Step 2: Implement `modules/ir_verify.py`**

Implement `# @start PDF-IR-VERIFY` ... `# @end PDF-IR-VERIFY`:
- Hard checks (`errors`):
  - Every `TextRun.footnote_ref` resolves to a `FootnoteDef.id` in the same `Section`.
  - Every `FootnoteDef.id` is referenced at least once in its `Section` (zero orphans).
  - Every `TocNode.target_id` (recursively across nested children) resolves to an existing `Section.id`.
  - Zero blocks fail `has_repetition_loop()` (Review Focus #2).
- Soft checks (`warnings`):
  - Within each `verse` section, collect non-`None` `VerseLine.line_num` values; infer `step` (mode of positive diffs, default `5`) and warn on non-monotonic jumps or gaps `> step` (Review Focus #4).
  - Count residual `\ufffd` / obvious ClearScan corrupt words per section and warn if `> 0.5%`.
  - Warn on empty content sections.
- When `strict=True` and `errors` is non-empty, raise `IrVerificationError` with formatted details.

- [ ] **Step 3: Run verification (including Review Focus #2 & #4)**

Run:
```bash
. .venv/bin/activate && python -c "
from modules.book_ir import BookIR, Metadata, Section, ParagraphBlock, StanzaBlock, VerseLine, TextRun, FootnoteDef, TocNode
from modules.ir_verify import verify_book_ir, IrVerificationError

ok_ir = BookIR(1, Metadata('T', 'A', 'tr'), [TocNode('Ch 1', 1, 'ch-001')], [
    Section('ch-001', 'Ch 1', '', 1, 'verse', [
        StanzaBlock([VerseLine(5, [TextRun('Bir'), TextRun('', footnote_ref='fn-1-1')]), VerseLine(10, [TextRun('İki')])])
    ], [FootnoteDef('fn-1-1', '1', [TextRun('Not.')])])
], [])
rep = verify_book_ir(ok_ir, strict=True)
assert not rep.errors and not rep.warnings and rep.verse_lines == 2 and rep.footnotes == 1

# Missing TOC target + orphan footnote + repetition loop -> hard errors
bad_ir = BookIR(1, Metadata('T', 'A', 'tr'), [TocNode('Missing', 1, 'ch-999')], [
    Section('ch-001', 'Ch 1', '', 1, 'prose', [ParagraphBlock([TextRun('Tekrar eden uzun bir satır metni. ' * 5)])], [FootnoteDef('fn-1-1', '1', [TextRun('Orphan.')])])
], [])
brep = verify_book_ir(bad_ir)
assert len(brep.errors) >= 3, brep.errors

# Non-monotonic verse counter -> warning
gap_ir = BookIR(1, Metadata('T', 'A', 'tr'), [], [
    Section('ch-001', 'I. Bölüm', '', 1, 'verse', [StanzaBlock([VerseLine(5, [TextRun('a')]), VerseLine(25, [TextRun('b')])])], [])
], [])
grep = verify_book_ir(gap_ir)
assert grep.warnings, grep
print('PASS')
"
```
Expected: `PASS`.

- [ ] **Step 4: Register anchor & commit**

Register `PDF-IR-VERIFY` in `anchor_map`, then commit:
```bash
git add modules/ir_verify.py anchor_map/anchors.jsonl
git commit -m "feat(pdf-ir): add automated BookIR quality and continuity verifier"
```

---

### Task 5: `[EPUB-PROF]` Device Profiles & Minimal Xteink-Safe CSS

**Files:**
- Create: `modules/epub_profiles.py`

**Interfaces:**
- Consumes: standard library only
- Produces:
  - `DeviceProfile(name: str, max_img_width: int, max_img_height: int, grayscale_images: bool, unicode_sup: bool, css_text: str)`
  - `to_unicode_sup(value: int | str) -> str`
  - `get_profile(name: str = "xteink-x4", unicode_sup: bool = False) -> DeviceProfile`

- [ ] **Step 1: Verify failing import**

Run:
```bash
. .venv/bin/activate && python -c "from modules.epub_profiles import get_profile, to_unicode_sup"
```
Expected: `FAIL` with `ModuleNotFoundError`.

- [ ] **Step 2: Implement `modules/epub_profiles.py`**

Implement `# @start EPUB-PROF` ... `# @end EPUB-PROF`:
- `to_unicode_sup(value)`: translates ASCII digits `0-9` via `str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")`.
- `xteink-x4` profile:
  - `max_img_width=480, max_img_height=800, grayscale_images=True`.
  - Clean minimal CSS with hanging-indent verse (`div.stanza { margin: 0.9em 0; }`, `p.v { margin: 0 0 0 1.6em; text-indent: -1.6em; text-align: left; }`, `sup.vn { font-size: 0.72em; }`, `p.subtext { font-style: italic; margin: 0.4em 0 0.8em 0; }`, `section.footnotes`, `aside.footnote`, `a.footnote-ref`).
  - Zero `display: table`, `display: table-cell`, `display: flex`, or `visibility: hidden`.
- `standard` profile: `max_img_width=1800, max_img_height=1800, grayscale_images=False`, richer desktop/tablet CSS.

- [ ] **Step 3: Run verification (including Review Focus #5 — CSS guardrails)**

Run:
```bash
. .venv/bin/activate && python -c "
from modules.epub_profiles import get_profile, to_unicode_sup
p = get_profile('xteink-x4')
for forbidden in ('display: table', 'table-cell', 'display: flex', 'visibility: hidden'):
    assert forbidden not in p.css_text, forbidden
assert 'text-indent: -1.6em' in p.css_text and p.max_img_width == 480 and p.grayscale_images
assert to_unicode_sup(5) == '⁵' and to_unicode_sup(125) == '¹²⁵'
ps = get_profile('standard', unicode_sup=True)
assert ps.max_img_width == 1800 and not ps.grayscale_images and ps.unicode_sup
print('PASS')
"
```
Expected: `PASS`.

- [ ] **Step 4: Register anchor & commit**

Register `EPUB-PROF` in `anchor_map`, then commit:
```bash
git add modules/epub_profiles.py anchor_map/anchors.jsonl
git commit -m "feat(epub): add xteink-x4 and standard device profiles with minimal CSS"
```

---

### Task 6: `[EPUB-RENDER]` Structured `BookIR` to Per-Chapter XHTML Spine Renderer

**Files:**
- Create: `modules/epub_render.py`

**Interfaces:**
- Consumes: `modules.book_ir.*`, `modules.epub_profiles.DeviceProfile`, `modules.epub_profiles.to_unicode_sup`
- Produces:
  - `RenderedSpine(filename: str, title: str, xhtml: str)`
  - `NavLink(title: str, level: int, href: str, children: list[NavLink])`
  - `render_book_spines(ir: BookIR, profile: DeviceProfile, css_href: str = "css/style.css") -> tuple[list[RenderedSpine], list[NavLink]]`

- [ ] **Step 1: Verify failing import**

Run:
```bash
. .venv/bin/activate && python -c "from modules.epub_render import render_book_spines, RenderedSpine, NavLink"
```
Expected: `FAIL` with `ModuleNotFoundError`.

- [ ] **Step 2: Implement `modules/epub_render.py`**

Implement `# @start EPUB-RENDER` ... `# @end EPUB-RENDER`:
- Assign deterministic filenames (`s00001.xhtml` for in-book `İçindekiler` if `ir.toc` is non-empty, then `s00002.xhtml`.. for each `Section`). Build `section_id -> filename` lookup.
- Render `HeadingBlock` as `<h{level} id="{sec.id}">` (on the first heading of each section) or `<h{level}>`.
- Render `ParagraphBlock` as `<p>` (or `<p class="subtext">` / `<p class="epigraph">` / `<p class="dialogue">` based on `role`).
- Render `StanzaBlock` as `<div class="stanza">` with one `<p class="v">` per `VerseLine`:
  - `line_num is not None` & `not profile.unicode_sup`: `<p class="v"><sup class="vn">{line_num}</sup>&#160;{runs}</p>`.
  - `line_num is not None` & `profile.unicode_sup`: `<p class="v">{to_unicode_sup(line_num)}&#160;{runs}</p>`.
  - `line_num is None`: `<p class="v">{runs}</p>`.
- Render `TextRun`: XML-escape text, wrap `bold` (`<strong>`), `italic` (`<em>`), `sup` (`<sup>`), `href` (`<a href="...">`), and `footnote_ref` as `<a class="footnote-ref" epub:type="noteref" role="doc-noteref" id="fnref-{fid}" href="#{fid}">{marker}</a>` (`<sup>{seq}</sup>` or `to_unicode_sup(seq)` when `unicode_sup=True`).
- Render section footnotes in `<section class="footnotes" epub:type="footnotes" role="doc-endnotes"><hr/>...</section>` with each note as `<aside class="footnote" epub:type="footnote" id="{fn.id}"><p><a class="footnote-num" href="#fnref-{fn.id}">{seq}.</a> {runs} <a class="footnote-backref" role="doc-backlink" href="#fnref-{fn.id}">↩</a></p></aside>`.
- Render in-book `İçindekiler` spine as clean nested `<ol class="toc-list">` links (works cleanly on 4.3" e-ink without wide table overflow).

- [ ] **Step 3: Run verification (including Review Focus #5 — block-level IDs & both sup modes)**

Run:
```bash
. .venv/bin/activate && python -c "
from modules.book_ir import BookIR, Metadata, Section, ParagraphBlock, StanzaBlock, VerseLine, TextRun, FootnoteDef, TocNode
from modules.epub_profiles import get_profile
from modules.epub_render import render_book_spines
from modules.xhtml_gate import find_xhtml_errors

ir = BookIR(1, Metadata('İlyada', 'Homeros', 'tr'), [TocNode('I. Bölüm', 1, 'ch-001')], [
    Section('ch-001', 'I. Bölüm', 'Veba ve Öfke', 1, 'verse', [
        ParagraphBlock([TextRun('Kanto özeti')], role='subtext'),
        StanzaBlock([
            VerseLine(None, [TextRun('Söyle tanrıça,')]),
            VerseLine(5, [TextRun('Buyruğu yerine'), TextRun('', footnote_ref='fn-1-1')]),
        ])
    ], [FootnoteDef('fn-1-1', '1', [TextRun('Zeus notu.')])])
], [])

spines, nav = render_book_spines(ir, get_profile('xteink-x4'))
assert len(spines) == 2  # İçindekiler + ch-001
for sp in spines:
    assert find_xhtml_errors(sp.xhtml) == [], (sp.filename, find_xhtml_errors(sp.xhtml))
    assert '<span id=' not in sp.xhtml
verse_doc = spines[1].xhtml
assert '<sup class=\"vn\">5</sup>' in verse_doc
assert '<p class=\"subtext\">Kanto özeti</p>' in verse_doc
assert '<aside class=\"footnote\" epub:type=\"footnote\" id=\"fn-1-1\">' in verse_doc
assert 'href=\"s00002.xhtml#ch-001\"' in spines[0].xhtml

spines_u, _ = render_book_spines(ir, get_profile('xteink-x4', unicode_sup=True))
assert '⁵&#160;Buyruğu' in spines_u[1].xhtml or '⁵\u00a0Buyruğu' in spines_u[1].xhtml
print('PASS')
"
```
Expected: `PASS`.

- [ ] **Step 4: Register anchor & commit**

Register `EPUB-RENDER` in `anchor_map`, then commit:
```bash
git add modules/epub_render.py anchor_map/anchors.jsonl
git commit -m "feat(epub): add BookIR-to-XHTML spine renderer with hanging-indent verse and block footnotes"
```

---

### Task 7: `[EPUB-PACK]` Package Assembly, Integrity Gate & Unified CLI

**Files:**
- Create: `modules/epub_pack.py`
- Modify: `main.py`

**Interfaces:**
- Consumes: `modules.book_ir.*`, `modules.pdf_ir_extract.*`, `modules.ocr_backend.*`, `modules.ir_verify.*`, `modules.epub_profiles.*`, `modules.epub_render.*`, `modules.xhtml_gate.ensure_xhtml`, `modules.xhtml_gate.ensure_xml`
- Produces:
  - `IntegrityError(Exception)`
  - `verify_epub_integrity(ir: BookIR, spines: list[RenderedSpine]) -> None`
  - `build_epub_from_ir(ir: BookIR, output_path: Path | str, profile: DeviceProfile, images_dir: Path | None = None) -> Path`
  - Updated `main.py` CLI supporting `--profile`, `--ocr-backend`, `--unicode-sup`, `--force-ocr`, `--no-ocr`, `--from-ir`, `--export-md`, `--max-pages`, `--start-page`, `--non-interactive`.

- [ ] **Step 1: Verify failing import**

Run:
```bash
. .venv/bin/activate && python -c "from modules.epub_pack import build_epub_from_ir, verify_epub_integrity"
```
Expected: `FAIL` with `ModuleNotFoundError`.

- [ ] **Step 2: Implement `modules/epub_pack.py` and update `main.py`**

Implement `# @start EPUB-PACK` ... `# @end EPUB-PACK`:
- `verify_epub_integrity(ir, spines)`:
  - Parse every spine with `lxml.etree.fromstring` (strict XML).
  - Collect `(filename, id)` for every block element (`h1..h6`, `p`, `div`, `section`, `aside`, `figure`, `table`) and verify zero `<span id=...>` link targets.
  - Verify every internal `<a href="...">` (skipping `http://`, `https://`, `mailto:`) resolves to an existing `(target_doc, target_id)`.
  - Verify every `aside[epub:type="footnote"]` `id` has `>= 1` referencing `a[epub:type="noteref"]`.
  - Verify zero prose paragraph (`len >= 50`) duplication beyond `BookIR` counts.
  - Raise `IntegrityError` with exact file + href/id diagnostics on any violation.
- `build_epub_from_ir()`:
  - Render spines + nav via `render_book_spines(ir, profile)`.
  - Run `ensure_xhtml()` on every spine, `titlepage.xhtml`, and `TOC.xhtml`; run `ensure_xml()` on `package.opf`, `toc.ncx`, and `container.xml`.
  - Run `verify_epub_integrity(ir, gated_spines)`.
  - Optimize only images referenced in `gated_spines` using `Pillow` (`thumbnail((profile.max_img_width, profile.max_img_height))`, `.convert("L")` when `profile.grayscale_images`, JPEG quality 82 or PNG optimize).
  - Write zip atomically to `output_path.with_suffix(".epub.tmp")` with `mimetype` uncompressed first, then `tmp.replace(output_path)`.
- Update `main.py` CLI:
  - Default pipeline: `PDF-IR` (`classify_pdf` → `extract_page_geoms` → `OcrSession` if `needs_ocr` → `assemble_book_ir` → `save_ir` → `verify_book_ir`) → `EPUB` (`build_epub_from_ir`).
  - Support `--from-ir <book_ir.json>` to rebuild EPUBs in <1 second without re-OCR.
  - Support `--export-md` to write `<stem>.md` alongside `book_ir.json`.

- [ ] **Step 3: Run verification (including Review Focus #5 — broken link rejection & atomic zip)**

Run:
```bash
. .venv/bin/activate && python -c "
import tempfile, zipfile
from pathlib import Path
from modules.book_ir import BookIR, Metadata, Section, StanzaBlock, VerseLine, TextRun, FootnoteDef, TocNode
from modules.epub_profiles import get_profile
from modules.epub_pack import build_epub_from_ir, verify_epub_integrity, IntegrityError
from modules.epub_render import RenderedSpine

ir = BookIR(1, Metadata('İlyada', 'Homeros', 'tr'), [TocNode('I. Bölüm', 1, 'ch-001')], [
    Section('ch-001', 'I. Bölüm', '', 1, 'verse', [
        StanzaBlock([VerseLine(5, [TextRun('Buyruğu'), TextRun('', footnote_ref='fn-1-1')])])
    ], [FootnoteDef('fn-1-1', '1', [TextRun('Not.')])])
], [])
out = Path(tempfile.mkdtemp()) / 'out.epub'
build_epub_from_ir(ir, out, get_profile('xteink-x4'))
with zipfile.ZipFile(out) as zf:
    names = zf.namelist()
    assert names[0] == 'mimetype' and zf.getinfo('mimetype').compress_type == zipfile.ZIP_STORED
    assert 'OPS/TOC.xhtml' in names and 'OPS/toc.ncx' in names and 'OPS/css/style.css' in names

# Broken link rejected before writing
bad_spine = RenderedSpine('s00001.xhtml', 'Bad', '<?xml version=\"1.0\" encoding=\"UTF-8\"?><html xmlns=\"http://www.w3.org/1999/xhtml\"><body><p><a href=\"#nonexistent\">x</a></p></body></html>')
raised = False
try:
    verify_epub_integrity(ir, [bad_spine])
except IntegrityError:
    raised = True
assert raised
print('PASS')
"
```
Expected: `PASS`.

- [ ] **Step 4: Register anchor & commit**

Register `EPUB-PACK` in `anchor_map`, then commit:
```bash
git add modules/epub_pack.py main.py anchor_map/anchors.jsonl
git commit -m "feat(epub): add EPUB 3+2 packager, link/footnote integrity gate, and unified CLI"
```

---

### Task 8: End-to-End Integration Check & Legacy Module Retirement

**Files:**
- Remove (after E2E verification passes): `modules/glyph_repair.py`, `modules/md_sanitize.py`, `modules/pdf2md.py`, `modules/mark2epub.py`, `modules/contents_toc.py`, `modules/structure_norm.py`, `modules/verse_lineno.py`
- Update: `anchor_map/anchors.jsonl` (remove retired legacy anchors only after removal)

**Interfaces:**
- Consumes: full `main.py` CLI (`PDF-IR` → `EPUB` → `XHT-GATE`)
- Produces: verified clean EPUBs on real *İlyada* pages (TOC + prose/footnote + Book 1 verse) and *Argonautika* (born-digital right-margin verse)

- [ ] **Step 1: Run E2E conversion on real *İlyada* slice (pages 5, 16, 87) and *Argonautika* (born-digital)**

Run:
```bash
. .venv/bin/activate && python main.py "data/argonautika.pdf" --profile xteink-x4 --non-interactive --max-pages 20 --start-page 0
```
Expected: `argonautika` classifies cleanly, builds valid `book_ir.json` and `argonautika.epub` passing `[PDF-IR-VERIFY]`, `[EPUB-PACK]` integrity gate, and `[XHT-GATE]`.

- [ ] **Step 2: Verify *İlyada* verse + footnote + TOC slice end-to-end**

Run a bounded 3-page *İlyada* conversion (pages 5, 16, 87 using cached `MoganOCR-TR-Q8_0`), verify:
- Zero ClearScan errors (`Akhilleus'un öfkesini`, `Halikarnas Balıkçısı`, `İlyada’da Tanrılar Dünyası`).
- Individual `<p class="v">` lines preserved with `<sup class="vn">5</sup>`, `<sup class="vn">10</sup>`, `<sup class="vn">15</sup>`, `<sup class="vn">20</sup>`.
- Page 16 footnote linked via recovered superscript anchor (`epub:type="noteref"` → `<aside epub:type="footnote" id="...">`).
- Zero `[XHT-GATE]` or `IntegrityError` failures.

- [ ] **Step 3: Retire legacy patch modules & verify clean imports**

```bash
git rm modules/glyph_repair.py modules/md_sanitize.py modules/pdf2md.py modules/mark2epub.py modules/contents_toc.py modules/structure_norm.py modules/verse_lineno.py
. .venv/bin/activate && python main.py --help
```
Expected: CLI help prints cleanly with zero references to retired modules.

- [ ] **Step 4: Commit retirement**

```bash
git commit -m "chore: retire legacy marker-pdf and regex glyph-patching modules"
```
