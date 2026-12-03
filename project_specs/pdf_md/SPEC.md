# Namespace: [PDF-MD] (PDF to Markdown)

## 1. Overview

Turns a PDF path or a directory of PDFs into sanitized, structurally normalized Markdown, a metadata JSON file, and extracted images. A single 2D PDF layout pass extracts the book's typesetting profile (running headers, imprint bounds, TOC pages, half-title part dividers, chapter-opening sinkage, margin verse counters, and bottom-rule footnote zones), `marker-pdf` performs page conversion, ClearScan text-layer corruption (including silent dropped letters) is auto-probed and repaired via batched visual-line OCR reconciled word-by-word against PDF character geometry, `marker-pdf` inline HTML/entity artifacts are sanitized, and bottom-of-page footnotes and page-break prose splits are normalized before saving `<stem>.md`.

## 2. Component Logic

### [PDF-MD-QUEUE] Queue input PDFs
- **Intent:** Build the list of PDF files to convert.
- **Logic:**
  1. If the path is a directory, collect every `*.pdf` in it.
  2. If the path is a PDF file, use that file alone.
  3. Exit with an error when the path is missing or not a PDF.

### [PDF-MD-LAYOUT] Extract unified 2D PDF layout and typesetting profile
- **Intent:** Scan a PDF's 2D character, vector-rule, and image geometry once into a cached `BookLayoutProfile` that authoritatively identifies running headers, frontmatter imprint bounds, TOC rows, part-divider half-titles, chapter openings, verse margin counters, and bottom footnote zones without book-specific literals.
- **Logic:**
  1. Open the PDF with `pypdfium2` (releasing page/textpage handles per iteration and caching by `(resolved_path, mtime_ns, size)`), group characters into physical visual lines split across `\ufffe`/`\x02` soft-hyphen wraps when vertical center jumps exceed `6 pt`, and compute page dimensions `(W, H)`, visual line bounding boxes, and full-page figure/map coverage (`image_area > 0.35 * W * H`).
  2. Identify repeating running headers from page-top lines (`y_top / H >= 0.89`) whose fuzzy key cluster repeats across `>= 3` pages (excluding bare page folios), recording both the book-wide `running_header_keys` set and per-page header status so continuation pages are distinguished from chapter-opening pages even when a running header repeats a chapter title (`I. Bölüm`, `XXIV. Bölüm`).
  3. Detect `imprint_end_page` from frontmatter copyright/imprint markers (`ISBN`, `Sertifika No`, `BASIM`, `©`, `yayın hakları`, publisher `Tel`/`www`), and extract `toc_pages` / `toc_rows` across 1-or-more `İçindekiler` pages while stripping dot/underscore leaders.
  4. Classify non-imprint, non-figure pages with `1..2` short alphabetic lines (`<= 45` letters, no terminal sentence punctuation) as `part_dividers` (exposing normalized `part_divider_keys` for half-title pages such as `ÖNSÖZ`, `İLYADA`, `ODYSSEİA`, `ARGONAUTİKA`, `EKLER`, `PERSEUS`), and classify pages lacking a repeating running header whose first heading line exhibits top sinkage (`y_top / H <= 0.88`) or display vertical drop (`gap_to_next >= 0.06 * H`) as `chapter_openings` (separating true chapter starts from mid-essay summary subheadings on continuation pages).
  5. Extract horizontal vector/strip rules in the lower page region to populate per-page `footnote_zones` (`body_first`, `body_last`, `fn_text`, and `is_cont` for wide continuation rules), and extract `verse_margin_counters` `(page_idx, counter_val, y_mid, verse_line_text, side)` wherever periodic numeric counters sit outside the body text column (`x0 < body_left - gap` on left-margin editions or `x0 > 0.72 * W` on right-margin editions) aligned within `|y_line - y_num| <= 5 pt` of a verse line.
- **Constraint:** Must contain zero hardcoded book, author, or series titles and complete a single-pass scan of a 700-page PDF in under 15 seconds on CPU.

### [PDF-MD-GLYPH] Repair corrupt PDF text-layer glyphs and ClearScan character drops via adaptive line OCR
- **Intent:** Probe PDF text-layer fidelity at startup, run either fast targeted OCR (on clean PDFs) or batched visual-line OCR (on corrupt ClearScan PDFs with silent letter drops), and reconcile `(PDF text, OCR text)` word-by-word without losing superscript footnote callouts or introducing foreign diacritics.
- **Logic:**
  1. Scan PDF text-page characters, charboxes, superscript height/baseline flags, and font descriptors with `pypdfium2`, grouping into `y`-split physical visual lines with neighbor-clamped crop boxes (`3.0 pt` horizontal padding; `1.5..4.0 pt` top / `1.5..3.5 pt` bottom clamped to `42%` of neighbor vertical gaps) and flagging explicit corrupt glyph patterns (`\ufffd`, private-use codepoints, intraword punctuation/digits, impossible casing, shared-box ligature artifacts) and rare/heading lines (`<= 125` lines or TOC/chapter-opening lines).
  2. Probe up to `32` clean-looking body visual lines distributed across the PDF with `PaddlePaddle/latin_PP-OCRv5_mobile_rec_onnx`:
     - When word disagreement at `conf >= 0.92` is `< 10%`, run targeted OCR only on flagged, heading, and TOC lines.
     - When word disagreement is `>= 10%` (corrupt ClearScan text layer silently dropping letters, e.g. `Aklleus`, `yazmşlar`, `Homeos Men`), render each page once (`scale=3.0`), slice visual line crops in NumPy, batch through width-bucketed `PP-OCRv5` ONNX (escalating lines with `conf < 0.88`, length-ratio mismatch, stem-internal `Î`+consonant OCR errors, or foreign pan-Latin/mixed-script characters to Surya), and persist cache entries keyed by `(pdf_fingerprint, page_idx, rounded_crop_box)`.
  3. Reconcile each OCR-verified visual line against its PDF visual line token-by-token via `SequenceMatcher`:
     - Heal silent ClearScan character/syllable drops and ligature errors from OCR (`Aklleus -> Akhilleus`, `öfesini -> öfkesini`, `yazmşlar -> yazmışlar`, `X. Bölü -> XIX. Bölüm`, `HASAN Ali -> HASAN ÂLİ`) whenever the OCR token passes Turkish + circumflex Latin alphabet validation (`[A-Za-zÇĞİÖŞÜçğıöşüİıÂâÊêÎîÔôÛû]`, permitting pure Greek citations `[Ἀρκτοῦρος]`).
     - Preserve superscript footnote callout digits/symbols identified from PDF charbox geometry (`height < 0.82 * line_median_h` or raised baseline) and retain valid Turkish diacritics (`İ`, `ı`, `ş`, `ğ`, `ü`, `ö`, `ç`) from the PDF token when the OCR token differs only by a dropped diacritic dot/cedilla (`İonya` over `Ionya`, `artık` over `artk`).
  4. Splice reconciled standalone headings, TOC table cells, context-anchored multi-word spans, and unique corrupt tokens into Markdown (supporting both fresh `convert_pdf` runs and re-healing existing `.md` files against their source PDF).

### [PDF-MD-CLEAN] Sanitize marker-pdf inline HTML and split entities
- **Intent:** Repair split HTML entities, orphan inline tags, and malformed numeric character references emitted by `marker-pdf` before Markdown rendering.
- **Logic:**
  1. Mask fenced code blocks and inline code spans so literal code content is untouched.
  2. Reassemble HTML entities split across inline tags by `marker-pdf` (`<(tag)>(&#?[A-Za-z0-9]*)</\1>([A-Za-z0-9]+;)` and adjacent tag-split entities):
     - Convert line-leading `<sup>&#</sup>x27;` followed by whitespace into `<sup>*</sup>` (ClearScan-corrupted asterisk footnote marker).
     - Unwrap bogus `<sup>` wrappers around quote entities (`<sup>&</sup>quot;` $\to$ `"`, non-footnote `<sup>&#</sup>x27;` $\to$ `'`), while preserving any leading superscript digits/symbols (`<sup>1&</sup>quot;` $\to$ `<sup>1</sup>"`).
     - Rejoin any other split valid entity (`&amp;`, `&lt;`, `&gt;`, numeric/named refs) cleanly outside the tag boundary.
  3. Balance inline formatting tags (`sup`, `sub`, `i`, `b`, `em`, `strong`, `u`, `small`, `mark`) per paragraph block by dropping unmatched closing tags and closing unclosed opening tags at the end of the line.
  4. Escape any remaining `&#` not followed by `[0-9]+;` or `[xX][0-9a-fA-F]+;` as `&amp;#` so CPython `HTMLParser.goahead` never aborts mid-stream on malformed character references.

### [PDF-MD-FOOT] Extract bottom-of-page footnotes and rejoin page-break prose splits
- **Intent:** Lift interleaved bottom-of-page footnotes (including inside `manzum` verse chapters, ClearScan unnumbered notes, editor/translator `*` notes, multi-page continuations, and short PDF footnotes dropped by `marker-pdf`) into linked Markdown footnotes, unwrap 2-column verse-counter tables, and rejoin prose paragraphs split across page boundaries without merging verse lines.
- **Logic:**
  1. Mask fenced code blocks, unwrap 2-column `marker-pdf` verse-counter Markdown tables (`| <verse line> | <optional counter> |`, where non-empty column-2 cells are ascending periodic line numbers) into plain verse blocks with each counter placed inline before its row text, skip PDF footnote zones already covered by existing `[^...]:` definitions and offset new `fn-N` IDs past any existing `fn-N` for strict idempotency, split internal `<sup>`-prefixed footnote lines out of multi-line blocks, and mark `manzum` (periodic-counter verse) blocks while ignoring mid-chapter running headers so verse paragraphs are never merged across page breaks.
  2. When the source PDF (or precomputed `BookLayoutProfile`) is available, obtain per-page `footnote_zones` and `body_first`/`body_last` anchors from `[PDF-MD-LAYOUT]` without re-scanning PDF vector rules separately.
  3. Align non-empty PDF footnote zones monotonically to Markdown paragraph spans across both prose and `manzum` sections via dynamic programming over character `n`-gram candidates, recover short PDF footnote zones omitted from Markdown by anchoring the PDF page's `body_last` to the matching Markdown block when its inline callout is present, and additionally detect standalone explicit footnote paragraphs (`^<sup>(\d{1,2}|[*†‡§•.\s]+|[ıIl])</sup>`) when no PDF zone covers them.
  4. Reassemble multi-page footnote continuations (via continuation rule width or unfinished prior footnote sentence + unmarked continuation block within the same chapter and `<= 2` pages), treat unnumbered `-ed.n.` / `-ç.n.` editor/translator notes as `*` markers without advancing numeric sequence, infer continuous chapter-scoped or per-page footnote sequence numbers, link matching inline callouts in the preceding blocks (`<sup>k</sup>`, Unicode `¹²³`, `wordk`, `word. k`, OCR-corrupted standalone `ı` for `1` outside Turkish `'ı` suffixes, or `*`/`\*`/`·` symbol markers without consuming Markdown `*italic*` delimiters, thousands/decimal numbers like `1.200` or `1,5`, or whitespace-separated `manzum` verse counters) to `[^fn-N]` references, and emit `[^fn-N]: ...` definitions.
  5. Rejoin consecutive plain prose (non-`manzum`) paragraphs split across lifted footnotes, verified PDF page turns lacking terminal punctuation, or explicit word-wrap hyphens (`word-\n\ncontinuation`), moving any hyphen-attached `[^fn-N]` callout past the rejoined word tail.
- **Constraint:** Must operate idempotently when re-run on already normalized Markdown (both with and without `pdf_path`) and must work in Markdown-only fallback mode when no PDF file is present.

### [PDF-MD-CONV] Convert one PDF
- **Intent:** Write Markdown, metadata, and images for one PDF.
- **Logic:**
  1. Load marker-pdf models and convert the PDF.
  2. Honor `--max-pages` and `--start-page` when both are set; otherwise convert the whole file.
  3. Extract `[PDF-MD-LAYOUT]` once for `input_path`, run `[PDF-MD-GLYPH]`, `[PDF-MD-CLEAN]`, and `[PDF-MD-FOOT]` (sharing `input_path` / layout profile) on `rendered.markdown`, then write `<stem>.md`, `<stem>_metadata.json`, and `images/` under the output directory.

### [PDF-MD-RUN] Command entry
- **Intent:** Convert each queued PDF, then hand the Markdown directory to EPUB packaging unless `--skip-epub` is set.
- **Logic:**
  1. Parse CLI arguments and queue PDFs.
  2. Convert each PDF unless `--skip-md` is set.
  3. Call EPUB conversion unless `--skip-epub` is set. `--non-interactive` accepts default metadata and skips the Markdown review prompt.
  4. Exit non-zero if any PDF failed.

## 3. Verification

### [PDF-MD-QUEUE]
```bash
. .venv/bin/activate && python -c "from pathlib import Path; import modules.pdf2md as p; q=p.add_pdfs_to_queue(Path('data/dokumen.pub_kahramanlar.pdf')); assert len(q)==1 and q[0].name=='dokumen.pub_kahramanlar.pdf'; print('PASS')"
```
Expected: `PASS`.

### [PDF-MD-LAYOUT]
```bash
. .venv/bin/activate && python -c "from pathlib import Path; from modules.pdf_layout import extract_book_layout; il=extract_book_layout(next(Path('data').glob('*lyada*.pdf'))); ar=extract_book_layout(Path('data/argonautika.pdf')); assert 'ilyada' in il.part_divider_keys and 'ilyada' in il.running_header_keys and len(il.chapter_openings)>=28 and any(c.side=='left' for c in il.verse_margin_counters), (il.part_divider_keys, len(il.chapter_openings)); assert 'argonautika' in ar.part_divider_keys and any(c.side=='right' for c in ar.verse_margin_counters) and sum(1 for z in ar.footnote_zones if z.fn_text)>=50; print('PASS')"
```
Expected: `PASS`.

### [PDF-MD-GLYPH]
```bash
. .venv/bin/activate && python -c "from modules.glyph_repair import _splice_markdown, reconcile_visual_line, LineJob; j_bad=LineJob('HASAN Ali YÜCEL KLASİKLER DİZİSİ ','HASAN Ali YÜCEL KLASİKLER DİZİSİ',3,(0.0,0.0,10.0,10.0),28,True,frozenset()); out1,_,_=_splice_markdown('# HASAN Ali YÜCEL KLASİKLER DİZİSİ\n',[j_bad],['HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ']); assert 'Ä' not in out1, out1; out2,_,_=_splice_markdown('Sıvı atıkları dışarı taşıirken Kirke geldi.\n',[LineJob('taşıirken Kirke','taşıirken Kirke',1,(0,0,5,5),14,False,frozenset({'taşıirken'}))],['taşıτken Kirke']); assert 'τ' not in out2, out2; out3,_,_=_splice_markdown('# HASAN ÄLİ YÜCEL KLASİKLER DİZİSİ\n',[j_bad],['HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ']); assert out3=='# HASAN ÂLİ YÜCEL KLASİKLER DİZİSİ\n', out3; rec=reconcile_visual_line(\"Peleusoğlu Aklleus'un öfesini İonya'da gönderdi.19\", \"Peleusoğlu Akhilleus'un öfkesini Ionya'da gönderdi.\", sup_tokens={'19'}); assert \"Akhilleus'un öfkesini\" in rec and \"İonya'da\" in rec and '19' in rec, rec; print('PASS')"
```
Expected: `PASS`.

### [PDF-MD-CLEAN]
```bash
. .venv/bin/activate && python -c "from modules.md_sanitize import sanitize_marker_markdown; s='<sup>&#</sup>x27; Elmasa benzer -ed.n.\n\n<sup>&</sup>quot;Diş sırası bende!\"\n\n<sup>&#</sup>x27;Düşen mezarı\n\n- 13. Foo</i> bar\n\nA &# B \x60<sup>&#</sup>x27;\x60 ve \x60\x60raw \x60 <sup>&#</sup>x27;\x60\x60\n'; out=sanitize_marker_markdown(s); assert '<sup>*</sup> Elmasa benzer' in out and '\"Diş sırası bende!\"' in out and \"'Düşen mezarı\" in out and '</i>' not in out and 'A &amp;# B' in out and '\x60<sup>&#</sup>x27;\x60' in out and '\x60\x60raw \x60 <sup>&#</sup>x27;\x60\x60' in out; print('PASS')"
```
Expected: `PASS`.

### [PDF-MD-FOOT]
```bash
. .venv/bin/activate && python -c "from modules.structure_norm import normalize_footnotes_and_breaks; s='Tragedyaların 1.200-1.500 dizeden ve 1,5 metreden oluşur. Hylas\'ı gördüler. *italik* ve veneri* terimi\n\n<sup>*</sup>Medikal bir terim. -ed.n.\n\nile şimdi yengeç\n\n<sup>1</sup>Yunan seramik sanatında Hidra tasviri.\n\nde sudan fırlayıp başladı. ı Sonra tavsi-\n\nye aldı.\n'; out=normalize_footnotes_and_breaks(s); assert '1.200-1.500' in out and '1,5 metreden' in out and \"Hylas'ı gördüler.\" in out and '*italik* ve veneri[^fn-1] terimi ile şimdi yengeç de sudan fırlayıp başladı.[^fn-2] Sonra tavsiye aldı.' in out and '[^fn-1]: Medikal bir terim. -ed.n.' in out and '[^fn-2]: Yunan seramik sanatında Hidra tasviri.' in out and normalize_footnotes_and_breaks(out)==out, out; tbl='# I. Kitap\n\n| İlk dize metni | 5 |\n|---|---|\n| İkinci dize metni | 10 |\n'; tout=normalize_footnotes_and_breaks(tbl); assert '|' not in tout and '5 İlk dize metni' in tout and '10 İkinci dize metni' in tout, tout; print('PASS')"
```
Expected: `PASS`.
