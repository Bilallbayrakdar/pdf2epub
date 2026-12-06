# Namespace: [PDF-IR] (PDF to Structured Book IR)

## 1. Overview

Converts a PDF book into a structured, resumable `BookIR` JSON representation without discarding 2D page layout. Classifies whether the embedded PDF text layer is trustworthy (`clean_digital`) or corrupt/missing (`needs_ocr`), extracts 2D page geometry once via `pypdfium2`, runs hardware-aware local `MoganOCR-TR` page OCR (Apple Silicon MLX, CUDA, or CPU `llama.cpp` GGUF) with atomic per-page caching on `needs_ocr` PDFs, aligns clean OCR text back onto 2D physical lines (preserving individual verse lines, stanza gaps, margin verse counters, bottom footnote rules, and superscript footnote callout anchors), and verifies output quality before EPUB compilation.

## 2. Component Logic

### [PDF-IR-CLASS] Classify PDF text layer and extract 2D page geometry
- **Intent:** Decide whether a PDF's embedded text layer can be trusted directly or must be replaced by page-image OCR, and extract per-page 2D geometry (`PageGeom`) alongside `BookLayoutProfile`.
- **Logic:**
  1. Reuse `extract_book_layout(pdf_path)` from `modules/pdf_layout.py` to obtain book-wide `imprint_end_page`, `toc_pages`, `running_header_keys`, `part_divider_pages`, `chapter_openings`, `footnote_zones`, and `verse_margin_counters`.
  2. Sample up to `24` body pages distributed across `[10%, 95%]` of the PDF and measure: (a) fraction of pages with zero/tiny embedded text (`< 40` chars), (b) replacement-char (`\ufffd`) and intraword-punctuation/digit token rate, (c) Turkish phonetic-anomaly token rate (consonant clusters, vowel-less tokens, missing-`r`/`ı` stems), and (d) charbox normalized-width inflation rate (`> 1.35×` per-character median, characteristic of ClearScan merged glyphs like `ri → m` / `rn → m`).
  3. Classify as `needs_ocr` when zero-text page rate `>= 0.20`, OR combined corrupt/anomaly word rate `>= 0.04`, OR charbox-width inflation rate `>= 0.025`; otherwise classify as `clean_digital`. Allow explicit CLI override (`--force-ocr` / `--no-ocr`).
  4. For every page, extract structured `PageGeom`: page dimensions `(W, H)`, top-to-bottom `VisualLine` records `(bbox, text, spans_with_style, is_verse_candidate, margin_counter, sup_anchors)` where `spans_with_style` captures italic/bold/superscript font flags and charbox geometry, `footnote_rule_y`, and filtered non-decorative `FigureBox` regions.
- **Constraint:** Must contain zero hardcoded book or author titles, release `pypdfium2` handles per page, and classify a 700-page PDF in under 15 seconds on CPU.

### [PDF-IR-OCR] Hardware-aware `MoganOCR-TR` page OCR with resumable cache
- **Intent:** Run local `MoganOCR-TR` page-image OCR on the best available hardware (Apple Silicon MLX, CUDA, or Linux CPU `llama.cpp` GGUF) with atomic per-page disk caching and repetition-loop recovery.
- **Logic:**
  1. Auto-detect runtime when `backend="auto"`:
     - `darwin` + `arm64` with `mlx_vlm` available → `mlx` backend using `moganai/MoganOCR-TR-MLX-8bit`.
     - `torch.cuda.is_available()` → `transformers` backend using `moganai/MoganOCR-TR` (`bfloat16`, `device_map="auto"`).
     - Otherwise → `llamacpp` backend using `moganai/MoganOCR-TR-GGUF` (`MoganOCR-TR-Q8_0.gguf` + `mmproj-MoganOCR-TR-F16.gguf`) via local `llama-server` (managed subprocess started once per run on a free localhost port, thread count capped to cgroup CPU quota via `/sys/fs/cgroup/cpu.max` or `os.cpu_count()`).
  2. Render each requested page from PDF at `150 DPI` (`scale = 150/72`, PNG bytes) and send prompt `"Sayfayı markdown olarak yaz."` with `temperature=0`, `enable_thinking=False`, `max_tokens=4000`, `image_max_tokens=1536`.
  3. Detect degenerate repetition loops (e.g. any `>= 30`-char substring repeated `>= 4` times or output hitting `max_tokens` with repeating suffix) and retry once with `repetition_penalty=1.15`.
  4. Write each completed page atomically (`*.tmp` → rename) to `<work_dir>/ocr_pages/p{page_idx:04d}.json` keyed by `(pdf_sha1_head, page_idx, model_id, dpi)` so interrupted runs resume immediately and cached pages generated on Apple Silicon can be packaged on Linux (and vice versa).
- **Constraint:** Strictly local inference (no external paid APIs); must cleanly terminate any spawned `llama-server` subprocess in a `finally` block on success, error, or interrupt.

### [PDF-IR-MODEL] Structured `BookIR` schema and geometry-aligned book assembler
- **Intent:** Combine 2D `PageGeom` with either direct `clean_digital` spans or `MoganOCR-TR` page outputs into a canonical, JSON-serializable `BookIR` preserving exact verse line breaks, margin line numbers, footnotes, subtexts, figures, and nested TOC.
- **Logic:**
  1. Define typed dataclasses in `modules/book_ir.py`: `BookIR(schema_version, metadata, toc, sections, figures)`, `Section(id, title, subtitle, level, kind, blocks, footnotes)`, blocks (`HeadingBlock`, `ParagraphBlock(runs, role)`, `StanzaBlock(lines: list[VerseLine])`, `TableBlock`, `FigureBlock`), `VerseLine(line_num, runs)`, `TextRun(text, italic, bold, sup, footnote_ref, href)`, `FootnoteDef(id, marker, runs)`, plus `save_ir(ir, path)`, `load_ir(path)`, and `export_markdown(ir)` for human review.
  2. For each page:
     - Strip `<header>...</header>`, `<footer>...</footer>`, bare page folios, and lines matching `BookLayoutProfile.running_header_keys`.
     - Partition page content into `body` and `footnote_raw` using `MoganOCR-TR` bottom footnote markers / `PageGeom.footnote_rule_y`.
     - Extract surviving non-decorative figures (`width >= 200`, `height >= 200`, `area >= 100_000`, non-blank) into `<work_dir>/images/`.
  3. **Verse-preserving line projection:** Classify each chapter/page block as `verse` vs `prose` via 2D geometry (periodic left/right margin counters in `BookLayoutProfile.verse_margin_counters`, or sustained short lines `< 0.72 * body_width` with stanza vertical gaps `> 1.35 * median_line_gap`). On `verse` pages in `needs_ocr` mode, align `MoganOCR-TR`'s clean token stream monotonically against `PageGeom.visual_lines` (using character-folded DP/anchor matching) to restore **every individual physical verse line break**, split stanzas at PDF vertical gaps (`> 1.35×` median), and attach exact `VerseLine.line_num` from `PageGeom.margin_counter` (validated monotonically per book/canto, filling single page-break omissions).
  4. **Footnote assembly & superscript callout recovery:** Merge multi-page footnote continuations (continuation rule width or non-terminal prior note), assign chapter-scoped sequential footnote IDs (`fn-{ch}-{n}`), and link callouts in body/verse `TextRun`s — first matching explicit superscripts/markers in text, then falling back to `PageGeom.sup_anchors` (PDF charbox superscript word anchors) when OCR omitted a tiny `*` or digit callout.
  5. **TOC, chapters & prose rejoining:** Parse printed `İçindekiler` tables (including multi-page TOCs) and align monotonically to `part_divider_pages` + `chapter_openings` (or synthesize TOC from `chapter_openings` when TOC-less), reconcile headings, classify subtexts (italicized speaker labels, canto summaries, translator notes), and rejoin prose paragraphs split across page turns/lifted footnotes while **never** merging `StanzaBlock` verse lines.
- **Constraint:** Must contain zero hardcoded book or author titles; `load_ir(save_ir(ir)) == ir` round-trip invariant must hold.

### [PDF-IR-VERIFY] Automated IR quality and integrity verifier
- **Intent:** Quantify conversion quality and catch OCR loops, verse line-number breaks, orphaned footnotes, and broken TOC links before EPUB generation.
- **Logic:**
  1. Scan `BookIR` and compute an `IrQualityReport`: total sections, verse line count, prose paragraph count, footnote count, figure count, and structured warning/error lists.
  2. Verify hard invariants (errors): every `TextRun.footnote_ref` resolves to a `FootnoteDef` in the same section; every `FootnoteDef` is referenced at least once; every `TocNode.target_id` resolves to an existing `Section.id`; zero repetition-loop blocks (`>= 30`-char span repeated `>= 4` times).
  3. Compute soft diagnostics (warnings): verse `line_num` step gaps or non-monotonic jumps within a book/canto, residual `\ufffd` / ClearScan anomaly rate per section, and empty sections.
  4. Print a concise summary table and return non-zero / raise `IrVerificationError` on hard invariant failures unless `--allow-warnings` is explicitly passed.

## 3. Verification

### [PDF-IR-CLASS]
```bash
. .venv/bin/activate && python -c "from pathlib import Path; from modules.pdf_ir_extract import classify_pdf, extract_page_geoms; il=next(Path('data').glob('*lyada*.pdf')); ar=Path('data/argonautika.pdf'); c_il=classify_pdf(il); assert c_il.mode=='needs_ocr', c_il; g=extract_page_geoms(il, page_indices=[5,16,87]); assert len(g)==3 and g[87].is_verse_page and any(l.margin_counter==5 for l in g[87].lines) and g[16].footnote_rule_y>0, g; print('PASS', c_il.mode)"
```
Expected: `PASS needs_ocr`.

### [PDF-IR-OCR]
```bash
. .venv/bin/activate && python -c "import tempfile; from pathlib import Path; from modules.ocr_backend import detect_backend, has_repetition_loop, OcrPageCache; assert detect_backend() in ('mlx','transformers','llamacpp'); assert has_repetition_loop('abc ' * 40) and not has_repetition_loop('Söyle tanrıça, Peleusoğlu Akhilleus\'un öfkesini söyle.'); c=OcrPageCache(Path(tempfile.mkdtemp()), 'fp1', 'mogan', 150); assert c.get(0) is None; c.put(0, 'merhaba'); assert c.get(0)=='merhaba'; print('PASS')"
```
Expected: `PASS`.

### [PDF-IR-MODEL]
```bash
. .venv/bin/activate && python -c "import tempfile; from pathlib import Path; from modules.book_ir import BookIR, Metadata, Section, StanzaBlock, VerseLine, TextRun, FootnoteDef, TocNode, project_ocr_to_verse_lines, save_ir, load_ir; pdf_lines=['Söyle tanrıça, Peleusoğlu Aklleus\'un öfesini söyle.', 'Acı üstüne acıyı Akhalara o kaheden öfke getdi,', '5 Buyruğu yerine geliyordu Zeus\'un,']; ocr='Söyle tanrıça, Peleusoğlu Akhilleus\'un öfkesini söyle. Acı üstüne acıyı Akhalara o kahreden öfke getirdi, 5 Buyruğu yerine geliyordu Zeus\'un,'; projected=project_ocr_to_verse_lines(pdf_lines, [None, None, 5], ocr); assert len(projected)==3 and projected[0].line_num is None and 'Akhilleus\'un öfkesini' in projected[0].plain_text() and projected[2].line_num==5 and projected[2].plain_text().startswith('Buyruğu'), projected; ir=BookIR(1, Metadata(title='T', creator='A', language='tr'), [TocNode('I. Bölüm', 1, 'ch-001')], [Section('ch-001', 'I. Bölüm', '', 1, 'verse', [StanzaBlock(projected)], [FootnoteDef('fn-1-1', '1', [TextRun('Not.')])])], []); p=Path(tempfile.mkdtemp())/'book_ir.json'; save_ir(ir, p); assert load_ir(p)==ir; print('PASS')"
```
Expected: `PASS`.

### [PDF-IR-VERIFY]
```bash
. .venv/bin/activate && python -c "from modules.book_ir import BookIR, Metadata, Section, ParagraphBlock, TextRun, FootnoteDef, TocNode; from modules.ir_verify import verify_book_ir; ok_ir=BookIR(1, Metadata('T','A','tr'), [TocNode('Ch 1',1,'ch-001')], [Section('ch-001','Ch 1','',1,'prose',[ParagraphBlock([TextRun('Metin'), TextRun('', footnote_ref='fn-1-1')])],[FootnoteDef('fn-1-1','1',[TextRun('Açıklama.')])])], []); rep=verify_book_ir(ok_ir); assert not rep.errors, rep; bad_ir=BookIR(1, Metadata('T','A','tr'), [TocNode('Missing',1,'ch-999')], ok_ir.sections, []); brep=verify_book_ir(bad_ir); assert brep.errors, brep; print('PASS')"
```
Expected: `PASS`.
